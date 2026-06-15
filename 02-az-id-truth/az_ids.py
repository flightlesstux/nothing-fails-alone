#!/usr/bin/env python3
"""AZ name to AZ ID mapping for the current account.

An AZ name like us-east-1a is an account-scoped alias: AWS assigns the
letters to physical zones independently per account, so two accounts'
us-east-1a are usually different physical zones. The AZ ID (use1-az4)
names the same physical zone for everyone, which is why AWS incident
reports use IDs. Read-only: the only calls are DescribeAvailabilityZones
and GetCallerIdentity. Exit code 0 on a completed run. Exit code 2 is
reserved for failures that make the run impossible: boto3 missing, no
credentials, no region, unknown profile, unreachable endpoint.

Companion lab for Part 2 of the "Nothing Fails Alone" series:
https://ercan.cloud/nothing-fails-alone-part-2-two-zones-one-cause/
"""

import argparse
import json
import sys

EXPLANATION = """\
The ZONE NAME column is an alias that only means something inside this
account. AWS shuffles the name-to-ID assignment per account to spread
load, so another account's {example_name} is usually a different
physical zone. The ZONE ID column is the physical zone and is the same
for every account.

Incident reports are written in IDs. The 2026-05-07 us-east-1 event was
reported as use1-az4; the March 2026 me-central-1 event as mec1-az2 and,
about eighteen hours later, mec1-az3. Without this table you cannot line
your resources up against either report, and "we are spread across a, b
and c" says nothing about which physical zones you are actually in."""


def fetch_mapping(session, botocore_exceptions):
    """One account's view: (account_label, region, [zone rows]).

    GetCallerIdentity is only used to label output; if it is denied the
    run continues with the profile name as the label.
    """
    ec2 = session.client("ec2")
    resp = ec2.describe_availability_zones(AllAvailabilityZones=False)
    zones = sorted(
        (
            {"name": z["ZoneName"], "id": z["ZoneId"], "state": z["State"]}
            for z in resp["AvailabilityZones"]
        ),
        key=lambda z: z["name"],
    )

    label = session.profile_name or "default"
    try:
        label = session.client("sts").get_caller_identity()["Account"]
    except (botocore_exceptions.ClientError,
            botocore_exceptions.BotoCoreError):
        print(f"warning: GetCallerIdentity denied; labelling this account "
              f"as profile '{label}'", file=sys.stderr)
    return label, session.region_name, zones


def print_table(rows, headers):
    widths = [
        max(len(headers[i]), max((len(r[i]) for r in rows), default=0))
        for i in range(len(headers))
    ]
    fmt = " | ".join(f"{{:<{w}}}" for w in widths)
    lines = [fmt.format(*headers)] + [fmt.format(*r) for r in rows]
    print(lines[0])
    print("-" * max(len(line) for line in lines))
    for line in lines[1:]:
        print(line)


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Print the AZ name to AZ ID mapping for the current account. "
            "Names are per-account aliases; IDs are physical zones and are "
            "what AWS incident reports use. Read-only; uses the default "
            "boto3 credential chain. Never modifies anything."
        ),
    )
    parser.add_argument("--region", help="AWS region (default: credential chain / AWS_REGION)")
    parser.add_argument("--profile", help="AWS profile name")
    parser.add_argument("--compare", metavar="PROFILE",
                        help="second AWS profile; print both mappings side "
                             "by side to show the same name resolving to "
                             "different physical zones")
    parser.add_argument("--json", action="store_true", dest="as_json",
                        help="emit the mapping as JSON instead of a table")
    args = parser.parse_args()

    # Imported after argparse so --help works without boto3 credentials
    # or, on a fresh clone, without boto3 installed at all.
    try:
        import boto3
        import botocore.exceptions
    except ImportError:
        print("boto3 is not installed: pip install boto3", file=sys.stderr)
        sys.exit(2)

    # Everything this tool prints depends on DescribeAvailabilityZones
    # succeeding for every requested account, so any failure here ends
    # the run. BotoCoreError covers NoRegionError, ProfileNotFound,
    # NoCredentialsError and EndpointConnectionError.
    try:
        session = boto3.Session(region_name=args.region,
                                profile_name=args.profile)
        label_a, region, zones_a = fetch_mapping(session,
                                                 botocore.exceptions)
        accounts = [(label_a, zones_a)]
        if args.compare:
            # Pin the second session to the first session's resolved
            # region: zone IDs from different regions never overlap and
            # the comparison would be meaningless.
            other = boto3.Session(region_name=region,
                                  profile_name=args.compare)
            label_b, _, zones_b = fetch_mapping(other, botocore.exceptions)
            accounts.append((label_b, zones_b))
    except (botocore.exceptions.BotoCoreError,
            botocore.exceptions.ClientError) as exc:
        print(f"Cannot map zones: {exc}", file=sys.stderr)
        sys.exit(2)

    if args.as_json:
        print(json.dumps({
            "region": region,
            "accounts": [
                {"account": label, "zones": zones}
                for label, zones in accounts
            ],
        }, indent=2))
        sys.exit(0)

    print(f"Region: {region}\n")
    if not args.compare:
        print_table(
            [(z["name"], z["id"], z["state"]) for z in zones_a],
            ("ZONE NAME", "ZONE ID", "STATE"),
        )
        print()
        print(EXPLANATION.format(example_name=zones_a[0]["name"]
                                 if zones_a else "us-east-1a"))
        sys.exit(0)

    label_b, zones_b = accounts[1]
    map_a = {z["name"]: z["id"] for z in zones_a}
    map_b = {z["name"]: z["id"] for z in zones_b}
    rows = []
    for name in sorted(set(map_a) | set(map_b)):
        id_a = map_a.get(name, "-")
        id_b = map_b.get(name, "-")
        same = "yes" if id_a == id_b and id_a != "-" else "NO"
        rows.append((name, id_a, id_b, same))
    print_table(rows, ("ZONE NAME", f"ACCOUNT {label_a}",
                       f"ACCOUNT {label_b}", "SAME PHYSICAL ZONE?"))
    print()
    mismatches = sum(1 for r in rows if r[3] == "NO")
    if mismatches:
        print(f"{mismatches} of {len(rows)} names resolve to different "
              "physical zones in these two accounts. Any placement rule, "
              "runbook, or incident lookup written in zone names is wrong "
              "in at least one of them.")
    else:
        print("These two accounts happen to agree on every name. That is "
              "luck, not a guarantee; a third account's mapping can still "
              "differ, so keep writing runbooks in zone IDs.")
    sys.exit(0)


if __name__ == "__main__":
    main()
