# Lab 03: Static Stability, Measured

Companion lab for [Part 3: The Fix Shares Fate With the Outage](https://ercan.cloud/nothing-fails-alone-part-3-fix-shares-fate/)

**This lab costs money.** `terraform apply` creates six t3.micro instances, an internet-facing ALB, and a VPC. It keeps costing money until you run `terraform destroy`. Run it in a sandbox account, never in production, and tear it down the same day.

## The claim being measured

Every failover plan that scales into the surviving AZ assumes the EC2 control plane answers when asked. During a zonal event, that assumption is exactly what is under load: AWS's own FIS documentation for the AZ power interruption scenario states that during such an event, EC2 API calls made by the Auto Scaling control plane to recover lost capacity will fail. Pre-provisioned capacity makes no such call. This lab builds both designs behind one ALB and measures the difference instead of asserting it.

## What gets built

Two paths to the same outcome, same AMI, same instance type, one ALB:

- **Path A (control-plane-dependent)**: an ASG with one instance per AZ at steady state and a target tracking scaling policy. Full capacity only while both zones are up. When a zone is lost, restoring capacity means the ASG calling `ec2:RunInstances` in the surviving zone.
- **Path B (statically stable)**: the same workload pre-provisioned at full post-failure capacity, two instances per AZ. Either AZ alone carries the whole load, so zone loss requires zero API calls. The cost is running double at steady state; that trade is the point, not a footnote.

Both ASGs and their instances carry the tag `AzImpairmentPower=IceAsg`, matching the default targeting tags of the FIS scenario in lab 04, so the game day hits both paths without edits.

```bash
terraform init
terraform apply -var 'region=eu-west-1' -var 'azs=["eu-west-1a","eu-west-1b"]'
terraform output          # note availability_zones: name -> AZ ID
```

The `availability_zones` output maps each AZ name to its AZ ID. The name is this account's alias; the ID is the physical zone (lab 02). Lab 04's templates and any incident correlation need the ID.

## Measuring

```bash
python3 measure.py --fail-az eu-west-1a          # dry run: prints the plan
python3 measure.py --fail-az euw1-az1 --yes      # AZ ID works too
python3 measure.py --fail-az eu-west-1a --yes --json
```

`measure.py` removes the failed zone's subnet from both ASGs and then terminates each group's in-service instances in that zone. The termination is load-bearing: subnet removal alone is a graceful migration, not zone loss. It triggers AZ rebalancing, and when rebalancing, EC2 Auto Scaling launches new instances before terminating the old ones, so the healthy count never dips and nothing gets measured. Terminating the instances is what zone loss does to a group: capacity gone, replacements only possible elsewhere. Then:

- **Path A**: waits for the fault to reach ELB target health, then times how long until the healthy target count is back at desired capacity. That interval is pure control plane: `RunInstances`, instance boot, health checks.
- **Path B**: observes target health for a settle window and records the minimum healthy count. Zone loss drops it from 4 healthy to 2, and 2 is exactly the post-failure requirement, so the pass condition (never below threshold, half of desired) is tested against a real dip rather than holding trivially. Path B's ASG will still try to replace the lost instances; the measurement shows the service does not depend on those calls succeeding.

Both ASGs get their original subnets restored when the run finishes, including on failure (`--no-restore` to skip); each ASG then replaces its terminated instances on its own. The script is a dry run unless `--yes` is passed.

Example output:

```
PATH                    | TIME TO RECOVER               | API CALLS REQUIRED                | SURVIVES CONTROL PLANE LOSS
--------------------------------------------------------------------------------------------------------------------------
path-a (control plane)  | 187s                          | yes: ec2:RunInstances via the ASG | no
path-b (static)         | 0s, capacity already in place | none                              | yes
```

Path A's number on a healthy day is its **best case**. The lab measures it with a cooperative control plane; lab 04 repeats the exercise with `InsufficientInstanceCapacity` injected, which is what the same fault looks like when the fix shares fate with the outage.

### Exit codes

- **0**: both paths behaved as claimed.
- **1**: the measurement ran and a claim failed: path A did not recover within `--timeout`, or path B dropped below threshold.
- **2**: the measurement could not run at all or did not finish: boto3 missing, no credentials, no region, unknown profile, unknown ASG or target group, `--fail-az` is not a zone the stack spans, or an API error aborted the measurement mid-run (partial numbers are printed but carry no verdict). One line on stderr, never a traceback.

## Teardown

```bash
terraform destroy
```

Do not skip this. The ALB bills hourly and six instances bill per second whether or not you are measuring anything.

## Required IAM permissions

Terraform needs the usual EC2, ELBv2 and Auto Scaling write permissions. `measure.py` needs `ec2:DescribeAvailabilityZones`, `ec2:DescribeSubnets`, `autoscaling:DescribeAutoScalingGroups`, `autoscaling:UpdateAutoScalingGroup`, `autoscaling:TerminateInstanceInAutoScalingGroup`, `elasticloadbalancing:DescribeTargetGroups`, and `elasticloadbalancing:DescribeTargetHealth`. `UpdateAutoScalingGroup` and `TerminateInstanceInAutoScalingGroup` are the mutating ones; scope both to the two lab ASGs if the account holds anything else.
