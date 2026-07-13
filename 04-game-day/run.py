#!/usr/bin/env python3
"""Game day runner for the FIS experiment templates in experiments/.

THIS SCRIPT INJECTS REAL FAULTS when run with --inject. It stops
instances, fails capacity API calls, and pauses volume IO in the
account and zone you point it at. Never run it against production.

Default is a dry run: placeholders are resolved, the experiment
template that would be created is printed, and nothing is sent to FIS
except the read-only DescribeAvailabilityZones call that turns the AZ
ID you give into this account's zone name. FIS instance and subnet
filters only accept the account-local zone name, while the capacity
error actions accept the physical AZ ID; lab 02 is about exactly this
split, and this script always reports the zone as both.

Exit codes: 0 for a completed dry run or an experiment that reached
'completed'; 1 when the experiment ended 'stopped', 'failed' or
'cancelled', or outlived --max-wait; 2 when the run could not happen at
all: boto3 missing, no credentials, no region, unknown profile, bad
template file, unknown AZ ID, or a placeholder with no flag to fill it.

Companion lab for Part 4 of the "Nothing Fails Alone" series:
https://ercan.cloud/nothing-fails-alone-part-4-testing-the-assumption/
"""

import argparse
import json
import re
import sys
import time
import uuid

TERMINAL = {"completed", "stopped", "failed", "cancelled"}
PLACEHOLDER = re.compile(r"\$\{([A-Z_]+)\}")
FLAG_FOR = {
    "AZ_ID": "--az-id",
    "AZ_NAME": "--az-id (the name is resolved from the ID)",
    "STOP_ALARM_ARN": "--alarm-arn",
    "FIS_ROLE_ARN": "--fis-role-arn",
    "DEPLOY_ROLE_ARN": "--deploy-role-arn",
    "WORKLOAD_ROLE_ARN": "--workload-role-arn",
}


def log(msg):
    print(msg, file=sys.stderr)


def now():
    return time.strftime("%H:%M:%S")


def load_template(path):
    """A template file is either a CreateExperimentTemplate payload or a
    compound document carrying one under 'fis_template' next to the
    approximation notes and the manual procedure."""
    with open(path) as f:
        doc = json.load(f)
    if "fis_template" in doc:
        return doc["fis_template"], doc.get("manual_iam_deny"), doc.get("approximation")
    return doc, None, None


def substitute(template, values):
    """Replace ${NAME} placeholders in every string of the template.
    Returns the filled template and the set of names still unresolved."""
    unresolved = set()

    def walk(node):
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        if isinstance(node, str):
            for name in PLACEHOLDER.findall(node):
                if name in values:
                    node = node.replace("${" + name + "}", values[name])
                else:
                    unresolved.add(name)
            return node
        return node

    return walk(template), unresolved


def drop_optional_role(template):
    """The AZ scenario ships with an empty IAM-role target ARN list and
    skips the capacity error action when nothing resolves. Mirror that
    when --workload-role-arn is not given."""
    dropped = False
    for target in template.get("targets", {}).values():
        arns = target.get("resourceArns")
        if isinstance(arns, list):
            kept = [a for a in arns if "${WORKLOAD_ROLE_ARN}" not in a]
            if len(kept) != len(arns):
                target["resourceArns"] = kept
                dropped = True
    return dropped


def healthy_count(elbv2, tg_arn):
    descs = elbv2.describe_target_health(
        TargetGroupArn=tg_arn)["TargetHealthDescriptions"]
    return sum(1 for d in descs if d["TargetHealth"]["State"] == "healthy")


def print_action_table(actions):
    headers = ("ACTION", "STATUS", "START", "END", "REASON")
    rows = []
    for name, act in sorted(actions.items()):
        state = act.get("state", {})
        start = act.get("startTime")
        end = act.get("endTime")
        rows.append((
            name,
            state.get("status", "-"),
            start.strftime("%H:%M:%S") if start else "-",
            end.strftime("%H:%M:%S") if end else "-",
            state.get("reason", "") or "",
        ))
    widths = [max(len(headers[i]), *(len(r[i]) for r in rows))
              for i in range(5)]
    fmt = " | ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    print("-" * len(fmt.format(*headers)))
    for row in rows:
        print(fmt.format(*row))


def print_manual_procedure(manual):
    log("\nManual half of the approximation (NOT executed by this script):")
    log(f"  why: {manual['why_manual']}")
    log(f"  policy document ({manual['policy_name']}):")
    log("    " + json.dumps(manual["policy_document"]))
    log(f"  apply:  {manual['apply_command']}")
    log(f"  remove: {manual['remove_command']}")
    log(f"  scope: {manual['scope']}")
    log(f"  time box: {manual['time_box']}")


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Resolve placeholders in an FIS experiment template, print "
            "it (default), or create and start it with --inject, then "
            "poll until a terminal state and print the timeline. "
            "INJECTS REAL FAULTS with --inject; never run against "
            "production."
        ),
    )
    parser.add_argument("template", help="path to a template JSON in experiments/")
    parser.add_argument("--az-id", help="physical AZ to fail, as an AZ ID "
                                        "(e.g. euw1-az1); resolved to this "
                                        "account's zone name via "
                                        "DescribeAvailabilityZones")
    parser.add_argument("--fis-role-arn", help="IAM role FIS assumes to run the experiment")
    parser.add_argument("--alarm-arn", help="CloudWatch alarm ARN for the stop condition")
    parser.add_argument("--workload-role-arn",
                        help="role whose EC2 capacity calls the AZ scenario "
                             "fails; omit to skip that action")
    parser.add_argument("--deploy-role-arn",
                        help="role denied capacity APIs in the control "
                             "plane loss template")
    parser.add_argument("--target-group-arn",
                        help="optional: sample this target group's healthy "
                             "count every poll as the measurement")
    parser.add_argument("--inject", action="store_true",
                        help="actually create the template and start the "
                             "experiment; without this, dry run")
    parser.add_argument("--poll-seconds", type=int, default=15)
    parser.add_argument("--max-wait", type=int, default=3600,
                        help="seconds to wait for a terminal state")
    parser.add_argument("--region", help="AWS region (default: credential chain / AWS_REGION)")
    parser.add_argument("--profile", help="AWS profile name")
    parser.add_argument("--json", action="store_true", dest="as_json",
                        help="emit the final result as JSON instead of a table")
    args = parser.parse_args()

    # Imported after argparse so --help works without boto3 credentials
    # or, on a fresh clone, without boto3 installed at all.
    try:
        import boto3
        import botocore.exceptions
    except ImportError:
        print("boto3 is not installed: pip install boto3", file=sys.stderr)
        sys.exit(2)

    try:
        template, manual, approximation = load_template(args.template)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Cannot run: {args.template}: {exc}", file=sys.stderr)
        sys.exit(2)

    # Session plus AZ resolution. Both templates are zone-scoped, so a
    # failure here means nothing can run: exit 2.
    try:
        session = boto3.Session(region_name=args.region,
                                profile_name=args.profile)
        ec2 = session.client("ec2")
        values = {}
        if args.az_id:
            zones = ec2.describe_availability_zones(
                ZoneIds=[args.az_id])["AvailabilityZones"]
            if not zones:
                print(f"Cannot run: AZ ID '{args.az_id}' not found in this "
                      "region", file=sys.stderr)
                sys.exit(2)
            values["AZ_ID"] = zones[0]["ZoneId"]
            values["AZ_NAME"] = zones[0]["ZoneName"]
            log(f"Failing zone: {values['AZ_NAME']} ({values['AZ_ID']}). "
                "The name goes into the instance and subnet filters, the "
                "ID into the capacity error actions.")
    except (botocore.exceptions.BotoCoreError,
            botocore.exceptions.ClientError) as exc:
        print(f"Cannot run: {exc}", file=sys.stderr)
        sys.exit(2)

    if args.fis_role_arn:
        values["FIS_ROLE_ARN"] = args.fis_role_arn
    if args.alarm_arn:
        values["STOP_ALARM_ARN"] = args.alarm_arn
    if args.workload_role_arn:
        values["WORKLOAD_ROLE_ARN"] = args.workload_role_arn
    if args.deploy_role_arn:
        values["DEPLOY_ROLE_ARN"] = args.deploy_role_arn

    template, unresolved = substitute(template, values)
    if "WORKLOAD_ROLE_ARN" in unresolved:
        if drop_optional_role(template):
            unresolved.discard("WORKLOAD_ROLE_ARN")
            log("note: no --workload-role-arn given; the IAM-role target "
                "resolves nothing and its capacity error action will be "
                "skipped (emptyTargetResolutionMode: skip)")
    if unresolved:
        for name in sorted(unresolved):
            print(f"Cannot run: placeholder ${{{name}}} unresolved; pass "
                  f"{FLAG_FOR.get(name, 'the matching flag')}",
                  file=sys.stderr)
        sys.exit(2)

    if approximation:
        log(f"\n{approximation['notice']}\n")

    if not args.inject:
        print(json.dumps(template, indent=2))
        if manual:
            print_manual_procedure(manual)
        log("\nDry run. Nothing was created or started. Re-run with "
            "--inject to run this experiment.")
        sys.exit(0)

    # Create and start. From here on faults are live.
    try:
        fis = session.client("fis")
        elbv2 = session.client("elbv2") if args.target_group_arn else None
        created = fis.create_experiment_template(
            clientToken=uuid.uuid4().hex, **template)
        template_id = created["experimentTemplate"]["id"]
        log(f"[{now()}] experiment template created: {template_id}")
        started = fis.start_experiment(
            clientToken=uuid.uuid4().hex, experimentTemplateId=template_id)
        experiment_id = started["experiment"]["id"]
        log(f"[{now()}] experiment started: {experiment_id}")
    except (botocore.exceptions.BotoCoreError,
            botocore.exceptions.ClientError) as exc:
        print(f"Cannot run: {exc}", file=sys.stderr)
        sys.exit(2)

    if manual:
        print_manual_procedure(manual)
        log("Attach the deny now if this game day includes it; the FIS "
            "actions above are already running.")

    last_status = None
    action_status = {}
    samples = []
    t0 = time.monotonic()
    experiment = started["experiment"]
    while time.monotonic() - t0 < args.max_wait:
        try:
            experiment = fis.get_experiment(id=experiment_id)["experiment"]
        except (botocore.exceptions.BotoCoreError,
                botocore.exceptions.ClientError) as exc:
            log(f"[{now()}] get_experiment failed: {exc}; retrying")
            time.sleep(args.poll_seconds)
            continue

        status = experiment["state"]["status"]
        if status != last_status:
            reason = experiment["state"].get("reason", "")
            log(f"[{now()}] experiment {status}"
                + (f" ({reason})" if reason else ""))
            last_status = status
        for name, act in experiment.get("actions", {}).items():
            a_status = act.get("state", {}).get("status")
            if action_status.get(name) != a_status:
                log(f"[{now()}]   action {name}: {a_status}")
                action_status[name] = a_status

        if elbv2:
            try:
                healthy = healthy_count(elbv2, args.target_group_arn)
                samples.append(
                    {"t": round(time.monotonic() - t0), "healthy": healthy})
                log(f"[{now()}]   healthy targets: {healthy}")
            except (botocore.exceptions.BotoCoreError,
                    botocore.exceptions.ClientError) as exc:
                log(f"[{now()}]   target health sample failed: {exc}")

        if status in TERMINAL:
            break
        time.sleep(args.poll_seconds)
    else:
        log(f"[{now()}] gave up after {args.max_wait}s; the experiment is "
            f"still running. Stop it with: aws fis stop-experiment --id "
            f"{experiment_id}")
        log(f"The experiment template {template_id} stays in the account; "
            "delete it when you are done with it: aws fis "
            f"delete-experiment-template --id {template_id}")
        sys.exit(1)

    result = {
        "experiment_id": experiment_id,
        "template_id": template_id,
        "status": last_status,
        "reason": experiment["state"].get("reason", ""),
        "actions": {
            name: act.get("state", {}).get("status")
            for name, act in experiment.get("actions", {}).items()
        },
    }
    if samples:
        result["healthy_targets"] = {
            "start": samples[0]["healthy"],
            "min": min(s["healthy"] for s in samples),
            "end": samples[-1]["healthy"],
            "samples": samples,
        }

    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        print_action_table(experiment.get("actions", {}))
        if samples:
            h = result["healthy_targets"]
            print(f"\nHealthy targets: start {h['start']}, "
                  f"min {h['min']}, end {h['end']} "
                  f"({len(samples)} samples)")

    # The template is not deleted here: an automatic delete could take
    # out a template the operator meant to rerun or audit. The note is
    # the cleanup mechanism.
    log(f"\nThe experiment template {template_id} stays in the account; "
        "delete it when you are done with it: aws fis "
        f"delete-experiment-template --id {template_id}")

    # A stopped experiment usually means the stop condition alarm did
    # its job; that is the guardrail working, but it is still not a
    # pass, so the exit code says so.
    sys.exit(0 if last_status == "completed" else 1)


if __name__ == "__main__":
    main()
