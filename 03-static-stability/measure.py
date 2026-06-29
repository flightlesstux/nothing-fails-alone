#!/usr/bin/env python3
"""Measures the static stability comparison built by main.tf.

Simulates the loss of one Availability Zone for both paths by removing
that zone's subnet from each Auto Scaling group and then terminating
the group's in-service instances in that zone. The termination is
load-bearing: subnet removal alone is a graceful migration, not zone
loss. It triggers AZ rebalancing, and when rebalancing, EC2 Auto
Scaling launches new instances before terminating the old ones, so the
healthy count never dips and nothing gets measured. Terminating the
instances is what zone loss does to a group: capacity gone,
replacements only possible elsewhere. For path A the script times how
long the EC2 control plane takes to restore healthy target count. For
path B it verifies the healthy target count never drops below the
post-failure threshold, because the capacity was already there.

THIS SCRIPT MUTATES THE TWO LAB ASGs. It is a dry run unless --yes is
passed, it restores both groups' original subnets when it finishes, and
it must never point at anything that is not the lab stack.

Unlike labs 01 and 02 this script is a gate, not a report, so the
exit code carries the verdict. 0 means both paths behaved as claimed,
1 means the measurement ran and a claim failed (path A did not recover
in time, or path B dropped below threshold), 2 means the measurement
could not run at all or did not finish: boto3 missing, no credentials,
no region, unknown profile, unknown ASG or target group, the failed AZ
is not one the stack uses, or an API error aborted the measurement
mid-run (partial numbers are printed but carry no verdict).

Companion lab for Part 3 of the "Nothing Fails Alone" series:
https://ercan.cloud/nothing-fails-alone-part-3-fix-shares-fate/
"""

import argparse
import json
import sys
import time

POLL_SECONDS = 5


def build_zone_map(ec2):
    """ZoneName -> ZoneId for the current account. Names are per-account
    aliases; the ID is the physical zone (lab 02)."""
    resp = ec2.describe_availability_zones()
    return {z["ZoneName"]: z["ZoneId"] for z in resp["AvailabilityZones"]}


def zone_label(name, zone_map):
    zid = zone_map.get(name)
    return f"{name} ({zid})" if zid else name


def resolve_fail_az(arg, zone_map):
    """Accept the failed AZ as either a name or an ID; return the name.
    Reporting always carries both (lab 02 is the reason)."""
    if arg in zone_map:
        return arg
    by_id = {zid: name for name, zid in zone_map.items()}
    if arg in by_id:
        return by_id[arg]
    return None


def get_asg(autoscaling, name):
    groups = autoscaling.describe_auto_scaling_groups(
        AutoScalingGroupNames=[name])["AutoScalingGroups"]
    return groups[0] if groups else None


def resolve_tg_arn(elbv2, name_or_arn):
    if name_or_arn.startswith("arn:"):
        return name_or_arn
    groups = elbv2.describe_target_groups(
        Names=[name_or_arn])["TargetGroups"]
    return groups[0]["TargetGroupArn"]


def healthy_count(elbv2, tg_arn):
    descs = elbv2.describe_target_health(
        TargetGroupArn=tg_arn)["TargetHealthDescriptions"]
    return sum(1 for d in descs if d["TargetHealth"]["State"] == "healthy")


def surviving_subnets(asg, subnet_az, fail_az):
    subnet_ids = [s.strip() for s in asg["VPCZoneIdentifier"].split(",")
                  if s.strip()]
    return [s for s in subnet_ids if subnet_az.get(s) != fail_az]


def instances_in_az(asg, fail_az):
    """InstanceIds of the group's in-service instances in one AZ."""
    return [i["InstanceId"] for i in asg.get("Instances", [])
            if i["AvailabilityZone"] == fail_az
            and i["LifecycleState"] == "InService"]


def terminate_in_az(autoscaling, asg, fail_az):
    """Terminate the group's in-service instances in the failed AZ.

    Removing the subnet is not enough: that alone triggers AZ
    rebalancing, and when rebalancing, EC2 Auto Scaling launches new
    instances before terminating the old ones, so target health never
    dips and the measurement reads a graceful migration as an outage
    survived. Zone loss takes the instances down; so does this.
    ShouldDecrementDesiredCapacity=False keeps the capacity debt on the
    books: the group still owes the replacements."""
    lost = instances_in_az(asg, fail_az)
    for instance_id in lost:
        autoscaling.terminate_instance_in_auto_scaling_group(
            InstanceId=instance_id, ShouldDecrementDesiredCapacity=False)
    return lost


def log(msg):
    print(msg, file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Simulate one AZ's loss against both lab ASGs (remove its "
            "subnet, then terminate its in-service instances) and "
            "measure: path A's time to restore capacity through the "
            "EC2 control plane versus path B's pre-provisioned "
            "capacity never dropping below threshold. Mutates the lab "
            "ASGs and terminates lab instances; dry run unless --yes. "
            "Restores original subnets on completion."
        ),
    )
    parser.add_argument("--fail-az", required=True,
                        help="AZ to fail, as a name (eu-west-1a) or an "
                             "AZ ID (euw1-az1)")
    parser.add_argument("--asg-a", default="static-stability-path-a",
                        help="path A Auto Scaling group name")
    parser.add_argument("--asg-b", default="static-stability-path-b",
                        help="path B Auto Scaling group name")
    parser.add_argument("--tg-a", default="static-stability-tg-a",
                        help="path A target group name or ARN")
    parser.add_argument("--tg-b", default="static-stability-tg-b",
                        help="path B target group name or ARN")
    parser.add_argument("--threshold", type=int, default=None,
                        help="healthy targets path B must never drop "
                             "below (default: half its desired capacity, "
                             "the full post-failure requirement)")
    parser.add_argument("--timeout", type=int, default=900,
                        help="seconds to wait for path A to recover")
    parser.add_argument("--settle", type=int, default=300,
                        help="seconds to observe path B after the fault")
    parser.add_argument("--yes", action="store_true",
                        help="actually mutate the ASGs; without this the "
                             "script prints the plan and exits")
    parser.add_argument("--no-restore", action="store_true",
                        help="leave the ASGs on the surviving subnet "
                             "(default is to restore both)")
    parser.add_argument("--region", help="AWS region (default: credential chain / AWS_REGION)")
    parser.add_argument("--profile", help="AWS profile name")
    parser.add_argument("--json", action="store_true", dest="as_json",
                        help="emit results as JSON instead of a table")
    args = parser.parse_args()

    # Imported after argparse so --help works without boto3 credentials
    # or, on a fresh clone, without boto3 installed at all.
    try:
        import boto3
        import botocore.exceptions
    except ImportError:
        print("boto3 is not installed: pip install boto3", file=sys.stderr)
        sys.exit(2)

    # Session, clients, zone map, both ASGs, both target groups, subnet
    # map. Any failure here means the measurement cannot run: exit 2.
    try:
        session = boto3.Session(region_name=args.region,
                                profile_name=args.profile)
        ec2 = session.client("ec2")
        autoscaling = session.client("autoscaling")
        elbv2 = session.client("elbv2")
        zone_map = build_zone_map(ec2)

        fail_az = resolve_fail_az(args.fail_az, zone_map)
        if fail_az is None:
            print(f"Cannot measure: '{args.fail_az}' is not an AZ name or "
                  f"AZ ID in this region", file=sys.stderr)
            sys.exit(2)

        asgs = {}
        for path, name in (("a", args.asg_a), ("b", args.asg_b)):
            asg = get_asg(autoscaling, name)
            if asg is None:
                print(f"Cannot measure: Auto Scaling group '{name}' not "
                      f"found. Is the lab stack applied?", file=sys.stderr)
                sys.exit(2)
            asgs[path] = asg

        tg_a = resolve_tg_arn(elbv2, args.tg_a)
        tg_b = resolve_tg_arn(elbv2, args.tg_b)

        all_subnets = set()
        for asg in asgs.values():
            all_subnets.update(
                s.strip() for s in asg["VPCZoneIdentifier"].split(",")
                if s.strip())
        subnet_az = {}
        resp = ec2.describe_subnets(SubnetIds=sorted(all_subnets))
        for s in resp["Subnets"]:
            subnet_az[s["SubnetId"]] = s["AvailabilityZone"]
    except (botocore.exceptions.BotoCoreError,
            botocore.exceptions.ClientError) as exc:
        print(f"Cannot measure: {exc}", file=sys.stderr)
        sys.exit(2)

    survivors = {p: surviving_subnets(asgs[p], subnet_az, fail_az)
                 for p in ("a", "b")}
    for p in ("a", "b"):
        asg = asgs[p]
        current = [s.strip() for s in asg["VPCZoneIdentifier"].split(",")
                   if s.strip()]
        if len(survivors[p]) == len(current) or not survivors[p]:
            print(f"Cannot measure: failing {zone_label(fail_az, zone_map)} "
                  f"would leave '{asg['AutoScalingGroupName']}' with "
                  f"{len(survivors[p])} of {len(current)} subnets; the "
                  "stack must span the failed zone and exactly one other",
                  file=sys.stderr)
            sys.exit(2)

    desired_a = asgs["a"]["DesiredCapacity"]
    desired_b = asgs["b"]["DesiredCapacity"]
    threshold = args.threshold if args.threshold is not None else desired_b // 2

    log(f"Failing zone:  {zone_label(fail_az, zone_map)}")
    log(f"Path A: '{asgs['a']['AutoScalingGroupName']}', desired "
        f"{desired_a}, must relaunch via the EC2 control plane")
    log(f"Path B: '{asgs['b']['AutoScalingGroupName']}', desired "
        f"{desired_b}, must never drop below {threshold} healthy")

    if not args.yes:
        log("\nDry run. Re-run with --yes to remove "
            f"{zone_label(fail_az, zone_map)} from both ASGs, terminate "
            "its in-service instances, measure, and restore the "
            "subnets.")
        sys.exit(0)

    originals = {p: asgs[p]["VPCZoneIdentifier"] for p in ("a", "b")}
    mutated = []
    result = {
        "fail_az": {"name": fail_az, "id": zone_map.get(fail_az)},
        "path_a": {"desired": desired_a, "recovered": False,
                   "seconds_to_recover": None},
        "path_b": {"desired": desired_b, "threshold": threshold,
                   "min_healthy": None, "held": False},
    }

    aborted = False
    try:
        # PATH A: remove the AZ's subnet, terminate its instances, then
        # time the control plane putting the capacity back.
        name_a = asgs["a"]["AutoScalingGroupName"]
        t0 = time.monotonic()
        autoscaling.update_auto_scaling_group(
            AutoScalingGroupName=name_a,
            VPCZoneIdentifier=",".join(survivors["a"]))
        mutated.append("a")
        lost = terminate_in_az(autoscaling, asgs["a"], fail_az)
        log(f"\n[path-a] {zone_label(fail_az, zone_map)} removed and its "
            f"{len(lost)} in-service instance(s) terminated; waiting "
            "for the fault to reach target health")

        dropped = False
        while time.monotonic() - t0 < args.timeout:
            healthy = healthy_count(elbv2, tg_a)
            if not dropped and healthy < desired_a:
                dropped = True
                log(f"[path-a] fault visible after "
                    f"{time.monotonic() - t0:.0f}s: {healthy}/{desired_a} "
                    "healthy; control plane must now replace capacity")
            if dropped and healthy >= desired_a:
                elapsed = time.monotonic() - t0
                result["path_a"]["recovered"] = True
                result["path_a"]["seconds_to_recover"] = round(elapsed)
                log(f"[path-a] recovered: {healthy}/{desired_a} healthy "
                    f"after {elapsed:.0f}s")
                break
            time.sleep(POLL_SECONDS)
        else:
            log(f"[path-a] did not recover within {args.timeout}s")

        # PATH B: same fault. No recovery to time; the claim under test
        # is that healthy count never drops below the post-failure
        # threshold. Zone loss drops it from desired to half, and half
        # is exactly the post-failure requirement, so the threshold is
        # tested against a real dip. The ASG will still try to replace
        # the lost instances, but the service does not depend on those
        # calls succeeding; lab 04 makes them fail on purpose.
        name_b = asgs["b"]["AutoScalingGroupName"]
        t0 = time.monotonic()
        autoscaling.update_auto_scaling_group(
            AutoScalingGroupName=name_b,
            VPCZoneIdentifier=",".join(survivors["b"]))
        mutated.append("b")
        lost = terminate_in_az(autoscaling, asgs["b"], fail_az)
        log(f"\n[path-b] {zone_label(fail_az, zone_map)} removed and its "
            f"{len(lost)} in-service instance(s) terminated; observing "
            f"for {args.settle}s")

        min_healthy = None
        while time.monotonic() - t0 < args.settle:
            healthy = healthy_count(elbv2, tg_b)
            if min_healthy is None or healthy < min_healthy:
                min_healthy = healthy
                log(f"[path-b] healthy count now {healthy} "
                    f"(threshold {threshold})")
            time.sleep(POLL_SECONDS)
        result["path_b"]["min_healthy"] = min_healthy
        result["path_b"]["held"] = (min_healthy is not None
                                    and min_healthy >= threshold)
        log(f"[path-b] minimum healthy over {args.settle}s: {min_healthy}")
    except (botocore.exceptions.BotoCoreError,
            botocore.exceptions.ClientError) as exc:
        aborted = True
        log(f"Measurement aborted: {exc}")
    finally:
        if mutated and not args.no_restore:
            for p in mutated:
                try:
                    autoscaling.update_auto_scaling_group(
                        AutoScalingGroupName=asgs[p]["AutoScalingGroupName"],
                        VPCZoneIdentifier=originals[p])
                    log(f"[restore] path-{p} subnets restored")
                except (botocore.exceptions.BotoCoreError,
                        botocore.exceptions.ClientError) as exc:
                    log(f"[restore] FAILED for path-{p}: {exc}; restore by "
                        f"hand: VPCZoneIdentifier={originals[p]}")

    a = result["path_a"]
    b = result["path_b"]
    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        time_a = (f"{a['seconds_to_recover']}s"
                  if a["recovered"] else f"not within {args.timeout}s")
        time_b = ("0s, post-failure capacity already in place"
                  if b["held"] else
                  f"threshold breached: min {b['min_healthy']} < {threshold}")
        rows = [
            ("path-a (control plane)", time_a,
             "yes: ec2:RunInstances via the ASG", "no"),
            ("path-b (static)", time_b, "none", "yes"),
        ]
        headers = ("PATH", "TIME TO RECOVER", "API CALLS REQUIRED",
                   "SURVIVES CONTROL PLANE LOSS")
        widths = [max(len(headers[i]), *(len(r[i]) for r in rows))
                  for i in range(4)]
        fmt = " | ".join(f"{{:<{w}}}" for w in widths)
        print(fmt.format(*headers))
        print("-" * len(fmt.format(*headers)))
        for row in rows:
            print(fmt.format(*row))

    if aborted:
        log("Exiting 2: an API error aborted the measurement; the "
            "numbers above are partial and carry no verdict.")
        sys.exit(2)
    sys.exit(0 if a["recovered"] and b["held"] else 1)


if __name__ == "__main__":
    main()
