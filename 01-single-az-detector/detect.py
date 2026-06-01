#!/usr/bin/env python3
"""Single-AZ concentration detector.

Scans the current account and region for resources that are one
Availability Zone away from an outage. Read-only: every API call is a
Describe*. Exit code 0 on a completed scan regardless of findings; this
is a report, not a gate. A check denied by IAM is skipped with a stderr
warning and the rest of the scan continues. Exit code 2 is reserved for
failures that make the whole scan impossible: boto3 missing, no
credentials, no region, unknown profile, unreachable endpoint.

Companion lab for Part 1 of the "Nothing Fails Alone" series:
https://ercan.cloud/nothing-fails-alone-part-1-az-isolation-held/
"""

import argparse
import json
import sys

SEV_ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2}

# Raft, etcd, ZooKeeper and similar quorum systems deploy in these sizes.
QUORUM_SIZES = (3, 5, 7)

WHY_QUORUM_IN_ONE_AZ = (
    "{count} instances in cluster placement group '{group}': a quorum-sized "
    "cluster in a group that is single-AZ by construction. Coinbase's matching "
    "engine ran 'as a Raft-based replicated cluster inside an AWS Cluster "
    "Placement Group'; when cooling failed in one data hall of use1-az4 on "
    "2026-05-07, the whole quorum lost power together and 'There was no "
    "automated cross-zone failover'. Roughly eight hours down while every "
    "other AZ stayed healthy."
)

WHY_CLUSTER_PG = (
    "{count} instance(s) in cluster placement group '{group}'. A cluster "
    "placement group is single-AZ by construction: correct for its latency "
    "purpose, wrong as a container for anything that must survive a zone."
)

WHY_SINGLE_AZ_ASG = (
    "Auto Scaling group spans exactly one AZ. Every replacement instance "
    "lands in the same zone; when that zone degrades, desired capacity "
    "cannot be met until a human edits the group."
)

WHY_RDS_SINGLE_AZ = (
    "MultiAZ is false: no synchronous standby. Zone loss means restore from "
    "snapshot or backup, measured in hours, not the sub-minute failover the "
    "DR plan probably assumes."
)

WHY_RDS_CLUSTER_ONE_AZ = (
    "All members of DB cluster '{cluster}' sit in one AZ. Aurora failover "
    "needs a reader in a different zone to fail over to; this cluster has "
    "nowhere to go."
)

WHY_ELASTICACHE = (
    "Replication group without Multi-AZ ({detail}). Zone loss takes the "
    "cache cold, and the resulting miss storm lands on the database at the "
    "worst possible moment."
)

WHY_CROSS_AZ_NAT = (
    "Private subnet in {subnet_az} routes 0.0.0.0/0 through a NAT gateway "
    "in {nat_az}. If {nat_az} goes down, instances in {subnet_az} lose "
    "outbound traffic even though their own zone is healthy."
)


def build_zone_map(ec2):
    """ZoneName -> ZoneId for the current account. Names are per-account
    aliases; the ID is the physical zone (Part 2 of the series)."""
    resp = ec2.describe_availability_zones()
    return {z["ZoneName"]: z["ZoneId"] for z in resp["AvailabilityZones"]}


def zone_label(name, zone_map):
    zid = zone_map.get(name)
    return f"{name} ({zid})" if zid else name


def build_subnet_map(ec2):
    """One DescribeSubnets pass, two maps: SubnetId -> AvailabilityZone
    name, and VpcId -> set of SubnetIds (needed by check_cross_az_nat to
    resolve main route table coverage)."""
    subnets = {}
    vpc_subnets = {}
    for page in ec2.get_paginator("describe_subnets").paginate():
        for s in page["Subnets"]:
            subnets[s["SubnetId"]] = s["AvailabilityZone"]
            vpc_subnets.setdefault(s["VpcId"], set()).add(s["SubnetId"])
    return subnets, vpc_subnets


def check_asgs(autoscaling, subnet_map, zone_map, findings):
    for page in autoscaling.get_paginator("describe_auto_scaling_groups").paginate():
        for asg in page["AutoScalingGroups"]:
            azs = set(asg.get("AvailabilityZones", []))
            vpc_zone = asg.get("VPCZoneIdentifier", "").strip()
            if vpc_zone:
                subnet_ids = [s.strip() for s in vpc_zone.split(",") if s.strip()]
                resolved = {subnet_map[s] for s in subnet_ids if s in subnet_map}
                if resolved:
                    azs = resolved
            if len(azs) == 1:
                az = next(iter(azs))
                findings.append({
                    "severity": "HIGH",
                    "check": "SINGLE_AZ_ASG",
                    "resource": f"asg/{asg['AutoScalingGroupName']}",
                    "az": zone_label(az, zone_map),
                    "why": WHY_SINGLE_AZ_ASG,
                })


def check_placement_groups(ec2, zone_map, findings):
    # DescribePlacementGroups is not paginated.
    groups = ec2.describe_placement_groups()["PlacementGroups"]
    cluster_groups = [g["GroupName"] for g in groups if g["Strategy"] == "cluster"]
    if not cluster_groups:
        return

    members = {}
    paginator = ec2.get_paginator("describe_instances")
    pages = paginator.paginate(Filters=[
        {"Name": "placement-group-name", "Values": cluster_groups},
        {"Name": "instance-state-name", "Values": ["pending", "running"]},
    ])
    for page in pages:
        for reservation in page["Reservations"]:
            for inst in reservation["Instances"]:
                group = inst["Placement"].get("GroupName", "")
                az = inst["Placement"].get("AvailabilityZone", "")
                members.setdefault(group, {"count": 0, "azs": set()})
                members[group]["count"] += 1
                members[group]["azs"].add(az)

    for group, data in sorted(members.items()):
        count = data["count"]
        azs = ", ".join(zone_label(a, zone_map) for a in sorted(data["azs"]))
        if count in QUORUM_SIZES:
            findings.append({
                "severity": "CRITICAL",
                "check": "QUORUM_IN_ONE_AZ",
                "resource": f"placement-group/{group}",
                "az": azs,
                "why": WHY_QUORUM_IN_ONE_AZ.format(count=count, group=group),
            })
        else:
            findings.append({
                "severity": "HIGH",
                "check": "CLUSTER_PLACEMENT_GROUP",
                "resource": f"placement-group/{group}",
                "az": azs,
                "why": WHY_CLUSTER_PG.format(count=count, group=group),
            })


def check_rds(rds, zone_map, findings):
    clusters = {}
    for page in rds.get_paginator("describe_db_instances").paginate():
        for db in page["DBInstances"]:
            az = db.get("AvailabilityZone", "")
            cluster = db.get("DBClusterIdentifier")
            if cluster:
                # Cluster members report MultiAZ per instance; zone
                # redundancy is a property of the member set.
                clusters.setdefault(cluster, set()).add(az)
                continue
            if not db.get("MultiAZ", False):
                findings.append({
                    "severity": "HIGH",
                    "check": "RDS_SINGLE_AZ",
                    "resource": f"rds/{db['DBInstanceIdentifier']}",
                    "az": zone_label(az, zone_map),
                    "why": WHY_RDS_SINGLE_AZ,
                })

    for cluster, azs in sorted(clusters.items()):
        azs.discard("")
        if len(azs) == 1:
            az = next(iter(azs))
            findings.append({
                "severity": "HIGH",
                "check": "RDS_CLUSTER_ONE_AZ",
                "resource": f"rds-cluster/{cluster}",
                "az": zone_label(az, zone_map),
                "why": WHY_RDS_CLUSTER_ONE_AZ.format(cluster=cluster),
            })


def check_elasticache(elasticache, zone_map, findings):
    for page in elasticache.get_paginator("describe_replication_groups").paginate():
        for rg in page["ReplicationGroups"]:
            multi_az = rg.get("MultiAZ", "disabled")
            node_groups = rg.get("NodeGroups", [])
            single_member = any(
                len(ng.get("NodeGroupMembers", [])) < 2 for ng in node_groups
            )
            if multi_az == "enabled" and not single_member:
                continue

            azs = set()
            for ng in node_groups:
                for member in ng.get("NodeGroupMembers", []):
                    if member.get("PreferredAvailabilityZone"):
                        azs.add(member["PreferredAvailabilityZone"])
            detail = ("a node group has a single member, no replica in any zone"
                      if single_member else f"MultiAZ is '{multi_az}'")
            findings.append({
                "severity": "HIGH",
                "check": "ELASTICACHE_SINGLE_AZ",
                "resource": f"elasticache/{rg['ReplicationGroupId']}",
                "az": ", ".join(zone_label(a, zone_map) for a in sorted(azs)) or "unknown",
                "why": WHY_ELASTICACHE.format(detail=detail),
            })


def check_cross_az_nat(ec2, subnet_map, vpc_subnets, zone_map, findings):
    nat_az = {}
    for page in ec2.get_paginator("describe_nat_gateways").paginate():
        for nat in page["NatGateways"]:
            if nat["State"] == "available" and nat.get("SubnetId") in subnet_map:
                nat_az[nat["NatGatewayId"]] = subnet_map[nat["SubnetId"]]
    if not nat_az:
        return

    explicitly_associated = set()
    route_tables = []
    for page in ec2.get_paginator("describe_route_tables").paginate():
        for rt in page["RouteTables"]:
            route_tables.append(rt)
            for assoc in rt.get("Associations", []):
                if assoc.get("SubnetId"):
                    explicitly_associated.add(assoc["SubnetId"])

    for rt in route_tables:
        # Only the default route: the WHY string claims 0.0.0.0/0, so the
        # code must check exactly that.
        nat_ids = {
            r["NatGatewayId"]
            for r in rt.get("Routes", [])
            if r.get("NatGatewayId")
            and r.get("State") == "active"
            and r.get("DestinationCidrBlock") == "0.0.0.0/0"
        }
        nat_ids &= set(nat_az)
        if not nat_ids:
            continue

        subnets = {
            a["SubnetId"] for a in rt.get("Associations", []) if a.get("SubnetId")
        }
        if any(a.get("Main") for a in rt.get("Associations", [])):
            # The main route table covers every subnet in the VPC that has
            # no explicit association.
            subnets |= vpc_subnets.get(rt["VpcId"], set()) - explicitly_associated

        for subnet_id in sorted(subnets):
            subnet_zone = subnet_map.get(subnet_id)
            if not subnet_zone:
                continue
            for nat_id in sorted(nat_ids):
                if nat_az[nat_id] != subnet_zone:
                    s_label = zone_label(subnet_zone, zone_map)
                    n_label = zone_label(nat_az[nat_id], zone_map)
                    findings.append({
                        "severity": "MEDIUM",
                        "check": "CROSS_AZ_NAT",
                        "resource": f"{subnet_id} -> {nat_id}",
                        "az": f"{s_label} -> {n_label}",
                        "why": WHY_CROSS_AZ_NAT.format(
                            subnet_az=s_label, nat_az=n_label),
                    })


def print_table(findings):
    if not findings:
        print("No single-AZ concentration found in this account and region.")
        return
    headers = ("SEVERITY", "RESOURCE", "AZ", "WHY")
    rows = [(f["severity"], f["resource"], f["az"], f["why"]) for f in findings]
    widths = [
        max(len(headers[i]), max(len(r[i]) for r in rows)) for i in range(3)
    ]
    fmt = f"{{:<{widths[0]}}} | {{:<{widths[1]}}} | {{:<{widths[2]}}} | {{}}"
    lines = [fmt.format(*headers)] + [fmt.format(*row) for row in rows]
    print(lines[0])
    # Separator as wide as the longest rendered line, header included.
    print("-" * max(len(line) for line in lines))
    for line in lines[1:]:
        print(line)
    print(f"\n{len(rows)} finding(s).")


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Read-only scan for resources one Availability Zone away from "
            "an outage: single-AZ ASGs, cluster placement groups holding "
            "quorums, single-AZ RDS, ElastiCache without Multi-AZ, and "
            "cross-AZ NAT dependencies. Uses the default boto3 credential "
            "chain. Never modifies anything."
        ),
    )
    parser.add_argument("--region", help="AWS region (default: credential chain / AWS_REGION)")
    parser.add_argument("--profile", help="AWS profile name")
    parser.add_argument("--json", action="store_true", dest="as_json",
                        help="emit findings as JSON instead of a table")
    args = parser.parse_args()

    # Imported after argparse so --help works without boto3 credentials
    # or, on a fresh clone, without boto3 installed at all.
    try:
        import boto3
        import botocore.exceptions
    except ImportError:
        print("boto3 is not installed: pip install -r requirements.txt",
              file=sys.stderr)
        sys.exit(2)

    # Session, clients, and the zone/subnet maps every check depends on.
    # A failure here means nothing can be scanned, so this is the only
    # path to exit 2 once boto3 is importable. BotoCoreError covers
    # NoRegionError and ProfileNotFound (raised at session or client
    # creation, not at call time), plus NoCredentialsError and
    # EndpointConnectionError.
    try:
        session = boto3.Session(region_name=args.region,
                                profile_name=args.profile)
        ec2 = session.client("ec2")
        autoscaling = session.client("autoscaling")
        rds = session.client("rds")
        elasticache = session.client("elasticache")
        zone_map = build_zone_map(ec2)
        subnet_map, vpc_subnets = build_subnet_map(ec2)
    except (botocore.exceptions.BotoCoreError,
            botocore.exceptions.ClientError) as exc:
        print(f"Cannot scan: {exc}", file=sys.stderr)
        sys.exit(2)

    # Each check fails alone. A denied API skips that check with a
    # warning and the scan reports whatever the other checks found:
    # this is a report, not a gate, so it degrades instead of aborting.
    findings = []
    checks = (
        ("asg", lambda: check_asgs(
            autoscaling, subnet_map, zone_map, findings)),
        ("placement-group", lambda: check_placement_groups(
            ec2, zone_map, findings)),
        ("rds", lambda: check_rds(rds, zone_map, findings)),
        ("elasticache", lambda: check_elasticache(
            elasticache, zone_map, findings)),
        ("cross-az-nat", lambda: check_cross_az_nat(
            ec2, subnet_map, vpc_subnets, zone_map, findings)),
    )
    skipped = []
    for name, run in checks:
        try:
            run()
        except botocore.exceptions.ClientError as exc:
            op = exc.operation_name
            code = exc.response.get("Error", {}).get("Code", "ClientError")
            print(f"warning: check '{name}' skipped: {op} failed with "
                  f"{code}; continuing with the remaining checks",
                  file=sys.stderr)
            skipped.append(name)
        except botocore.exceptions.BotoCoreError as exc:
            print(f"warning: check '{name}' skipped: {exc}; continuing "
                  "with the remaining checks", file=sys.stderr)
            skipped.append(name)

    findings.sort(key=lambda f: (SEV_ORDER[f["severity"]], f["resource"]))

    if args.as_json:
        print(json.dumps(findings, indent=2))
    else:
        print_table(findings)
    if skipped:
        print(f"\nnote: {len(skipped)} check(s) skipped "
              f"({', '.join(skipped)}); findings above are only from the "
              "checks that completed", file=sys.stderr)
    sys.exit(0)


if __name__ == "__main__":
    main()
