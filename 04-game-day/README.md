# Lab 04: Game Day

Companion lab for [Part 4: Testing the Assumption Nobody Tests](https://ercan.cloud/nothing-fails-alone-part-4-testing-the-assumption/)

**This lab injects real faults.** With `--inject`, it stops EC2 instances, makes capacity API calls fail, and pauses EBS volume IO in whatever account and zone your credentials point at. Run it only in a sandbox account, only against the lab 03 stack or resources you tagged for it on purpose, and never anywhere near production. Both experiments require a CloudWatch alarm as a stop condition; do not remove that requirement.

## The two experiments

### `experiments/az-power-interruption.json`

The [AZ Availability: Power Interruption](https://docs.aws.amazon.com/fis/latest/userguide/az-availability-scenario.html) scenario from the AWS FIS scenario library, parameterized for this lab. It induces the documented symptoms of a full power loss in one AZ: tagged instances in the zone are stopped for the duration, launch requests for the zone return `InsufficientInstanceCapacity` (AWS's docs state plainly that during a real AZ power interruption, the EC2 API calls the Auto Scaling control plane makes to recover lost capacity will fail), EBS volume IO is paused, subnet connectivity is denied, RDS clusters with a writer in the zone are failed over, and ElastiCache replication groups get zone power interrupted. Actions that find no targets are skipped, so against the lab 03 stack only the EC2 and ASG actions fire.

Targeting is by tag plus zone, using the scenario's default tag key `AzImpairmentPower` (lab 03's ASGs already carry `IceAsg`). The zone appears in two forms, and the difference is the point of lab 02:

- The instance and subnet **filters** (`Placement.AvailabilityZone`, `AvailabilityZone`) and the EBS, RDS and ElastiCache target parameters take this account's **zone name** in the documented scenario.
- The two capacity error **actions** (`aws:ec2:api-insufficient-instance-capacity-error`, `aws:ec2:asg-insufficient-instance-capacity-error`) take `availabilityZoneIdentifiers`, which is documented to accept **AZ IDs** as well as names.

You hand `run.py` the AZ ID (the physical zone, the thing an incident report names) and it resolves the account-local name for the filters via `DescribeAvailabilityZones`, then fills both placeholder forms. Incident reports do not come in your account's names; your tooling should accept IDs.

Two divergences from the scenario as documented, both deliberate: the published scenario ships with an **empty stop condition value**, which this lab refuses to inherit (`run.py` exits rather than start an experiment without an alarm ARN), and the documentation page also describes an `aws:arc:start-zonal-autoshift` recovery action that is not present in the page's own JSON snapshot; this template follows the published JSON. The FIS console scenario library carries the newest revision if you want it.

### `experiments/control-plane-loss.json`

**An approximation, labelled as one, in the file and here.** FIS has no action that takes the EC2 control plane away, and nothing you can rent injects a real control plane outage. The honest substitute is making the control plane answer "no": FIS injects `InsufficientInstanceCapacity` on the workload ASGs' launch requests and on the deploy role's capacity calls in the failed zone, and a **manual, scoped, time-boxed IAM deny** (`ec2:RunInstances`, `autoscaling:*`, `cloudformation:*`) covers what FIS cannot, the runbook's "just push the emergency stack" step. The deny is applied and removed by hand with the commands recorded in the file; `run.py` prints them and never executes them. Never attach the deny to the role you will need to remove it.

What it does not reproduce is written in the file's `approximation` key: real control plane degradation is latency and brownout rather than clean errors, it can hit services this file does not touch (ELB, Route 53, IAM, the console), reads keep working here so dashboards look better than they would, and a real event can be regional rather than one zone's capacity. The blog post carries the same caveats. If someone tells you they simulated control plane loss, ask which of these four they covered.

## Running

```bash
# Dry run: resolves placeholders, prints the template, starts nothing.
python3 run.py experiments/az-power-interruption.json \
  --az-id euw1-az1 \
  --fis-role-arn arn:aws:iam::111111111111:role/fis-game-day \
  --alarm-arn arn:aws:cloudwatch:eu-west-1:111111111111:alarm:game-day-abort

# Same command with --inject starts the experiment and polls
# fis.get_experiment until a terminal state, printing the timeline.
# Add --target-group-arn (lab 03's target_group_a_arn output) to sample
# healthy target counts as the measurement.
python3 run.py experiments/az-power-interruption.json \
  --az-id euw1-az1 \
  --fis-role-arn ... --alarm-arn ... \
  --target-group-arn ... \
  --inject
```

The control plane loss template additionally requires `--deploy-role-arn` (the role whose capacity calls get denied; it is the point of the experiment, so `run.py` refuses to run without it).

Every `--inject` run creates a new experiment template and leaves it in the account: `run.py` never deletes it, because an automatic delete could remove a template you meant to rerun or audit. The run output prints the template ID; clean up when you are done with it:

```bash
aws fis delete-experiment-template --id <template-id>
```

### Exit codes

- **0**: dry run completed, or the experiment reached `completed`.
- **1**: the experiment ended `stopped`, `failed` or `cancelled`, or outlived `--max-wait`. A `stopped` experiment usually means your stop condition alarm fired: the guardrail worked, the test still did not pass.
- **2**: the run could not happen at all: boto3 missing, no credentials, no region, bad template file, unknown AZ ID, or an unresolved placeholder. One line on stderr, never a traceback.

## What a pass looks like

Run this against the lab 03 stack, failing one of its two zones:

- **AZ power interruption**: path B's target group never drops below its post-failure threshold (2 healthy) while the experiment runs. Path A's target group drops to half and **stays there for the full fault duration**, because the same experiment that stopped its instances is feeding its replacement launches `InsufficientInstanceCapacity`. Compare that to path A's recovery time from lab 03's `measure.py`, which was measured against a cooperative control plane: the difference between those two numbers is the size of the assumption your DR plan is making.
- **Control plane loss**: the workload keeps serving on pre-provisioned capacity (path B unaffected, path A degraded), while the deploy role's attempts to launch capacity fail and, with the IAM deny attached, the emergency CloudFormation path fails too. Measure time-to-detect as well: how long before a human noticed the fix was not working?

What to record for both: healthy target count over time (run.py samples it with `--target-group-arn`), the experiment timeline run.py prints (which action ran when), and whether the stop condition fired.

## Requirements

- Resources tagged with the scenario's tag values (`AzImpairmentPower`: `IceAsg`, `StopInstances`, `ApiPauseVolume`, `DisruptSubnet`, `DisruptRds`, `DisruptElasticache` as applicable). Lab 03 tags its ASGs and instances with `IceAsg` already.
- An FIS experiment role (`--fis-role-arn`) that FIS can assume, with the scenario's documented permissions attached: see [the scenario's permissions section](https://docs.aws.amazon.com/fis/latest/userguide/az-availability-scenario.html) for the full policy.
- A CloudWatch alarm (`--alarm-arn`) that fires when your workload's real user-facing metric goes bad. An experiment without a meaningful stop condition is not a test, it is a bet.
- The caller of `run.py` needs `fis:CreateExperimentTemplate`, `fis:StartExperiment`, `fis:GetExperiment`, `ec2:DescribeAvailabilityZones`, and `elasticloadbalancing:DescribeTargetHealth` for the sampling option.

## What FIS does and does not simulate here

Worth stating plainly, because the lab's credibility rests on it. The power interruption scenario stops instances through the normal `StopInstances` API: an orderly shutdown, not a power cut, so nothing tests crash consistency. Fargate tasks and pods are not covered. RDS Multi-AZ clusters with two readable standbys are not supported by the scenario. The control plane itself stays healthy throughout, except for the specific capacity APIs the scenario fails on purpose, which is exactly why the second template exists and why it is only an approximation.
