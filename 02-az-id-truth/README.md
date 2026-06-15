# Lab 02: AZ ID Truth

Companion lab for [Part 2: Two Zones, Eighteen Hours, One Cause](https://ercan.cloud/nothing-fails-alone-part-2-two-zones-one-cause/)

AWS reports incidents in AZ IDs, not AZ names. The March 2026 me-central-1 event was reported as `mec1-az2`, then `mec1-az3` about eighteen hours later, while `mec1-az1` stayed up. The May 2026 us-east-1 event was `use1-az4`. If your inventory says `us-east-1a`, you cannot line it up against either report, because a zone name is an account-scoped alias: AWS assigns the letters to physical zones independently per account, so two accounts' `us-east-1a` are usually different physical zones. "We are spread across a, b and c" is a statement about your account's naming, not about physical spread.

## What it does

`az_ids.py` calls `ec2.describe_availability_zones(AllAvailabilityZones=False)` through the default boto3 credential chain and prints the name-to-ID mapping for the current account and region. Read-only: the only calls are `DescribeAvailabilityZones` and `GetCallerIdentity` (the latter only to label output, and the run continues if it is denied).

```bash
python3 az_ids.py                          # this account's mapping
python3 az_ids.py --json                   # machine-readable
python3 az_ids.py --region eu-west-1
python3 az_ids.py --compare other-profile  # two accounts side by side
```

### Exit codes

- **0**: the run completed and the mapping was printed.
- **2**: the run could not happen at all. boto3 not installed, no credentials, no region configured, unknown profile, or `DescribeAvailabilityZones` failed for any requested account. One line on stderr, never a traceback.

## Single account output

```
ZONE NAME  | ZONE ID  | STATE
------------------------------
eu-west-1a | euw1-az1 | available
eu-west-1b | euw1-az2 | available
eu-west-1c | euw1-az3 | available
```

Followed by the point: the left column is a per-account alias, the right column is the physical zone, and incident reports are written in the right column.

## Compare mode

`--compare <profile>` reads a second profile's mapping in the **same region** (the second session is pinned to the first session's resolved region, since zone IDs from different regions never overlap) and prints them side by side:

```
ZONE NAME  | ACCOUNT 111111111111 | ACCOUNT 222222222222 | SAME PHYSICAL ZONE?
------------------------------------------------------------------------------
us-east-1a | use1-az4             | use1-az2             | NO
us-east-1b | use1-az6             | use1-az4             | NO
us-east-1c | use1-az1             | use1-az1             | yes
```

The same name resolving to different IDs is the normal case, not the exception. In the example above, account 111111111111's `us-east-1a` is `use1-az4`, the zone in the May 2026 report; account 222222222222's `us-east-1a` is somewhere else entirely. A shared runbook that says "evacuate us-east-1a" does two different things in these two accounts.

## Why this matters for the other labs

Lab 01 prints every finding's AZ as both name and ID for exactly this reason. Lab 04's FIS templates need both forms: the capacity-error actions accept AZ IDs directly, but the instance and subnet target filters only take this account's zone name, so the game day runner resolves the ID you give it into the local name first. This lab is the two-line API call that makes that resolution visible.

## Required IAM permissions

`ec2:DescribeAvailabilityZones` (hard requirement) and `sts:GetCallerIdentity` (labelling only; the run degrades to profile names without it). The AWS managed `ReadOnlyAccess` policy covers both.
