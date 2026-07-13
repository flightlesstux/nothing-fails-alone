# Nothing Fails Alone

Companion code for the "Nothing Fails Alone" series on [ercan.cloud](https://ercan.cloud), four parts on the two assumptions every disaster recovery plan rests on and nobody tests: that Availability Zones fail independently, and that the control plane answers when you need to deploy the fix. 2026 tested both. The labs here let you test them on your own account before an incident does it for you.

## Blog series

All four parts in reading order live at [ercan.cloud/series/nothing-fails-alone](https://ercan.cloud/series/nothing-fails-alone/).

| # | Date | Title | Link |
|---|------|-------|------|
| 1 | 2026-06-03 | AZ Isolation Held. Your Architecture Didn't. | [ercan.cloud/nothing-fails-alone-part-1-az-isolation-held](https://ercan.cloud/nothing-fails-alone-part-1-az-isolation-held/) |
| 2 | 2026-06-17 | Two Zones, Eighteen Hours, One Cause | [ercan.cloud/nothing-fails-alone-part-2-two-zones-one-cause](https://ercan.cloud/nothing-fails-alone-part-2-two-zones-one-cause/) |
| 3 | 2026-07-01 | The Fix Shares Fate With the Outage | [ercan.cloud/nothing-fails-alone-part-3-fix-shares-fate](https://ercan.cloud/nothing-fails-alone-part-3-fix-shares-fate/) |
| 4 | 2026-07-15 | Testing the Assumption Nobody Tests | [ercan.cloud/nothing-fails-alone-part-4-testing-the-assumption](https://ercan.cloud/nothing-fails-alone-part-4-testing-the-assumption/) |

## Labs

```
01-single-az-detector/   read-only scan for single-AZ concentration           -> Part 1
02-az-id-truth/          us-east-1a is an account alias, use1-az4 is not      -> Part 2
03-static-stability/     measures pre-provisioned capacity against
                         control-plane-dependent failover                     -> Part 3
04-game-day/             FIS experiments for AZ loss and control-plane loss   -> Part 4
```

Each lab has its own README with usage and required permissions.

## Prerequisites

- Python >= 3.12 and boto3
- An AWS account with read-only credentials (labs 01 and 02)
- Terraform >= 1.9 (lab 03)
- AWS Fault Injection Service permissions (lab 04)

## Safety

Labs 01 and 02 are read-only: every API call is a `Describe*` or `List*`, nothing is created, modified, or deleted. Labs 03 and 04 are not: lab 03 creates resources and lab 04 injects faults through FIS. Run 03 and 04 in a sandbox account, never in production.

## License

MIT, copyright 2026 Ercan Ermis.
