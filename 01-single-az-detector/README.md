# Lab 01: Single-AZ Concentration Detector

Companion lab for [Part 1: AZ Isolation Held. Your Architecture Didn't.](https://ercan.cloud/nothing-fails-alone-part-1-az-isolation-held/)

On 2026-05-07, cooling units failed in one data hall of `use1-az4` in us-east-1 and racks lost power. AWS's blast radius held: the other zones stayed healthy. Coinbase went down for roughly eight hours anyway, because its matching engine ran as a Raft cluster inside a cluster placement group, which is single-AZ by construction, and there was no automated cross-zone failover. This detector answers the question that incident raises for your own account: which of my resources are one AZ away from the same outcome?

## What it does

`detect.py` scans the current account and region through the default boto3 credential chain and prints one row per finding. It reports, it never changes anything: every API call is a `Describe*`.

### Exit codes

- **0**: the scan ran. Findings or not, skipped checks or not: this is a report, not a gate.
- **2**: the scan could not run at all. boto3 not installed, no credentials, no region configured, unknown profile, or the initial `DescribeAvailabilityZones` / `DescribeSubnets` calls failed. One line on stderr, never a traceback.

A denied API on an individual check does not abort the scan. If your role lacks, say, `elasticache:DescribeReplicationGroups`, that check is skipped with a one-line stderr warning naming the denied operation, the remaining checks still run, whatever was found is printed, and the exit code stays 0. A trailing stderr note lists which checks were skipped, so check stderr before trusting a clean table.

```bash
pip install -r requirements.txt
python3 detect.py                     # table output
python3 detect.py --json              # machine-readable
python3 detect.py --region eu-west-1 --profile prod
```

## The checks

| Check | Source APIs | What it flags |
|-------|-------------|---------------|
| `SINGLE_AZ_ASG` | `autoscaling:DescribeAutoScalingGroups`, `ec2:DescribeSubnets` | Auto Scaling groups whose AZ list has length 1, or whose `VPCZoneIdentifier` subnets all resolve to one AZ |
| `CLUSTER_PLACEMENT_GROUP` | `ec2:DescribePlacementGroups`, `ec2:DescribeInstances` | Running instances inside a `cluster` strategy placement group, grouped by group name |
| `QUORUM_IN_ONE_AZ` | same as above | A cluster placement group holding exactly 3, 5, or 7 instances: the shape of a Raft, etcd, or ZooKeeper quorum, all in one zone |
| `RDS_SINGLE_AZ` | `rds:DescribeDBInstances` | Standalone DB instances with `MultiAZ` false |
| `RDS_CLUSTER_ONE_AZ` | same as above | DB clusters whose members all sit in one AZ, so failover has nowhere to go |
| `ELASTICACHE_SINGLE_AZ` | `elasticache:DescribeReplicationGroups` | Replication groups with `MultiAZ` not enabled, or a node group with a single member |
| `CROSS_AZ_NAT` | `ec2:DescribeSubnets`, `ec2:DescribeNatGateways`, `ec2:DescribeRouteTables` | Private subnets in AZ X whose default route goes through a NAT gateway in AZ Y |

Every AZ is reported as both the name and the AZ ID, for example `us-east-1a (use1-az4)`. The name is an alias randomized per account; the ID is the physical zone. Part 2 of the series and lab 02 are about exactly that distinction: the Coinbase incident happened in `use1-az4`, and without the ID you cannot tell whether that was your `us-east-1a`.

## Severities

- **CRITICAL**: a quorum-shaped workload concentrated in one zone. This is the exact pattern that took Coinbase down; zone loss removes the majority and no failover is possible.
- **HIGH**: a single resource or group whose availability is capped by one zone. Zone loss takes it out; recovery requires a human or a restore.
- **MEDIUM**: a cross-AZ dependency. The resource survives its own zone but silently depends on another one; a zone loss elsewhere still breaks it.

## Reading the output

```
SEVERITY | RESOURCE                      | AZ                     | WHY
CRITICAL | placement-group/matching-prod | us-east-1a (use1-az4)  | 3 instances in cluster placement group ...
HIGH     | asg/api-workers               | us-east-1c (use1-az2)  | Auto Scaling group spans exactly one AZ ...
MEDIUM   | subnet-0abc -> nat-0def       | us-east-1b (use1-az6) -> us-east-1a (use1-az4) | Private subnet in ...
```

The `WHY` column states the failure mode, not just the configuration. A finding is not automatically wrong: a cluster placement group is the right tool for latency-bound workloads. The question the table asks is whether anything in it must survive a zone, and whether anyone has decided that on purpose.

## Required IAM permissions

Read-only: `ec2:DescribeAvailabilityZones`, `ec2:DescribeSubnets`, `ec2:DescribePlacementGroups`, `ec2:DescribeInstances`, `ec2:DescribeNatGateways`, `ec2:DescribeRouteTables`, `autoscaling:DescribeAutoScalingGroups`, `rds:DescribeDBInstances`, `elasticache:DescribeReplicationGroups`. The AWS managed `ReadOnlyAccess` policy covers all of them.

`ec2:DescribeAvailabilityZones` and `ec2:DescribeSubnets` are the only hard requirements: every check depends on the zone and subnet maps, so a denial there stops the scan (exit 2). A role missing any of the others loses only the corresponding check, which is skipped with a stderr warning while the rest of the scan completes (exit 0).
