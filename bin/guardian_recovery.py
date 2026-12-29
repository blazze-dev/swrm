#!/usr/bin/env python3
"""Guardian stage 7: bounded automatic recovery planner (M48, #346).

Stages 1-6 (M42-M47, parent #215) observe health, decide admission,
gate every dispatch entry point and aggregate a recovery timeline.
The remaining #215 acceptance item is *bounded automatic responses*:
when a lane is down or work was blocked during a pause, recovery was
still a human reading the timeline and acting by hand.

This module is slice 1: a pure, plan-only planner. It consumes the
M47 timeline aggregate plus an explicit policy and emits a bounded
action plan. It executes nothing, writes nothing (except an explicit
``--out``), and never touches in-flight work.

Candidate actions:

- ``restart_lane`` -- a ``lane:`` subject whose current decision is
  ``pause_new`` with an open pause episode whose snapshot states
  include ``down``. A manually drained subject is never planned for
  restart and a drain is never cleared here.
- ``reschedule_unsent`` -- work that provably never went out: either
  dispatches blocked during a pause episode that has since closed
  (subject currently ``allow``), or explicit work items whose
  ``submission_state`` is ``unsent`` for a currently-allowed subject.

Hard guardrails:

- No policy, no actions: without an explicit policy dict the plan is
  empty (opt-in; default behaviour is byte-identical to today).
- The planner has no ``kill`` action at all; in-flight work is
  untouchable by construction.
- Work items with ``uncertain`` or ``in_flight`` submission state are
  never planned for reschedule; they are recorded as skipped.
- Every action carries a fingerprint (subject + action + episode
  start); the same fingerprint inside the cooldown window (per
  ``prior_actions``) is not re-planned -- no action storm.
- ``max_actions`` budget and ``per_subject_cap`` truncate the plan;
  truncation is counted in the output, never silent.
- Malformed timeline/policy/work-item input fails loud
  (``ValueError`` / CLI exit 2), never a silently empty plan.
  M87 (#542) extends this to semantic corruption: present-but-
  malformed state-deciding fields (NaN cooldown/timestamps,
  ``open: "false"``, ``snapshot_states: "down"``, duplicate
  subjects/work items, typo'd policy keys) raise instead of being
  coerced into a restart/reschedule candidate or bypassing the
  cooldown. Missing optional fields keep legacy defaults.

Execution, ledger writes and real evidence are slice 2 (#348).
Stdlib only, no network, no LLM. No existing subcommand signature,
CLI name, bin path, ``OPENSWARM_*`` variable or SKILL contract
changes; this is a new standalone preview entry, like the timeline.
"""

import argparse
import hashlib
import json
import math
import sys
import time

SCHEMA = "guardian-recovery-plan/1"
ACTIONS = ("reschedule_unsent", "restart_lane")
MAX_SUBJECTS = 1000
MAX_WORK_ITEMS = 10000
MAX_PRIOR_ACTIONS = 10000

MAX_PLAN_AGE_S = 86400
# M87: semantic-corruption bounds. The timeline producer
# (guardian_timeline) caps subjects at 1000, subject length at 200
# and ledger lines at 200000; mirror those so a hand-fed or corrupt
# timeline cannot exceed what the real producer can emit.
TIMELINE_SCHEMA = "guardian-timeline/1"
MAX_SUBJECT_LEN = 200
MAX_EPISODES_PER_SUBJECT = 200000
DECISIONS = ("allow", "pause_new", "bypassed", "error")
SNAPSHOT_STATES = ("down", "degraded", "stale", "unknown",
                   "drained", "ok")
# Policy keys the planner owns, plus the executor-owned ``hooks``
# block that shares the same policy document (guardian_recovery_exec
# validates its contents; the planner only tolerates its presence).
POLICY_KEYS = frozenset(("max_actions", "cooldown_s",
                         "per_subject_cap", "allowed_actions",
                         "max_plan_age_s", "hooks"))

DEFAULT_POLICY = {
    "max_actions": 5,
    "cooldown_s": 900,
    "per_subject_cap": 2,
    "allowed_actions": list(ACTIONS),
    # M62: executor refuses plans older than this; a stale plan was
    # minted against a timeline that may no longer hold.
    "max_plan_age_s": 900,
}


def _num(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _epoch(value):
    """Finite epoch seconds >= 0 as float, or None if malformed."""
    number = _num(value)
    if number is None or not math.isfinite(number) or number < 0:
        return None
    return number


def _clean_id(value):
    """Non-empty, unpadded string id, or None if malformed."""
    if not isinstance(value, str) or not value \
            or value != value.strip() or len(value) > MAX_SUBJECT_LEN:
        return None
    return value


def _fingerprint(subject, action, episode_started_at):
    raw = "%s|%s|%s" % (subject, action, episode_started_at)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def merge_policy(policy):
    """Validate an explicit policy dict; raise ValueError if malformed."""
    if not isinstance(policy, dict):
        raise ValueError("policy must be a JSON object")
    unknown = sorted(str(key) for key in policy
                     if key not in POLICY_KEYS)
    if unknown:
        # A typo'd key (cooldown_sec) used to silently default the
        # bound it meant to set (M87).
        raise ValueError("policy has unknown keys: %s" % unknown)
    merged = dict(DEFAULT_POLICY)
    merged["allowed_actions"] = list(DEFAULT_POLICY["allowed_actions"])
    for key in ("max_actions", "per_subject_cap"):
        if key in policy:
            value = policy[key]
            if isinstance(value, bool) or not isinstance(value, int) \
                    or value < 0:
                raise ValueError("policy %s must be an int >= 0" % key)
            merged[key] = value
    if "cooldown_s" in policy:
        value = _num(policy["cooldown_s"])
        if value is None or not math.isfinite(value) or value < 0:
            # NaN made every cooldown comparison false, so the same
            # fingerprint was re-planned inside its cooldown (M87).
            raise ValueError(
                "policy cooldown_s must be a finite number >= 0")
        merged["cooldown_s"] = value
    if "max_plan_age_s" in policy:
        value = _num(policy["max_plan_age_s"])
        if value is None or value <= 0 or value > MAX_PLAN_AGE_S \
                or value != value or value in (float("inf"),):
            raise ValueError(
                "policy max_plan_age_s must be a finite number in "
                "(0, %d]" % MAX_PLAN_AGE_S)
        merged["max_plan_age_s"] = value
    if "allowed_actions" in policy:
        allowed = policy["allowed_actions"]
        if not isinstance(allowed, list) or not allowed or \
                any(action not in ACTIONS for action in allowed) or \
                len(set(allowed)) != len(allowed):
            raise ValueError(
                "policy allowed_actions must be a non-empty subset of %s"
                % (list(ACTIONS),))
        merged["allowed_actions"] = list(allowed)
    return merged


def _validate_episode(subject, episode):
    """One pause episode: present fields must be well-formed (M87).

    Missing optional fields keep their legacy defaults; a present
    but malformed state-deciding field (``open: "false"``,
    ``snapshot_states: "down"``, ``blocked: true``,
    ``started_at: NaN``) used to be coerced by truthiness/substring
    membership into a real restart candidate, silently skipped, or
    crash with a traceback the CLI does not catch.
    """
    if not isinstance(episode, dict):
        raise ValueError(
            "timeline subject %s pause episode malformed: %r"
            % (subject, episode))
    if "open" in episode and not isinstance(episode["open"], bool):
        raise ValueError(
            "timeline subject %s episode open must be a bool: %r"
            % (subject, episode["open"]))
    stamps = {}
    for field in ("started_at", "ended_at"):
        value = episode.get(field)
        if value is not None:
            value = _epoch(value)
            if value is None:
                raise ValueError(
                    "timeline subject %s episode %s must be a finite "
                    "epoch >= 0 or null: %r"
                    % (subject, field, episode.get(field)))
        stamps[field] = value
    if episode.get("open") and stamps["ended_at"] is not None:
        raise ValueError(
            "timeline subject %s open episode carries ended_at %r"
            % (subject, episode["ended_at"]))
    if stamps["started_at"] is not None \
            and stamps["ended_at"] is not None \
            and stamps["ended_at"] < stamps["started_at"]:
        raise ValueError(
            "timeline subject %s episode ends before it starts: %r"
            % (subject, episode))
    duration = episode.get("duration_seconds")
    if duration is not None:
        number = _num(duration)
        if number is None or not math.isfinite(number) or number < 0:
            raise ValueError(
                "timeline subject %s episode duration_seconds must "
                "be a finite number >= 0 or null: %r"
                % (subject, duration))
        if stamps["started_at"] is not None \
                and stamps["ended_at"] is not None and abs(
                    number - (stamps["ended_at"]
                              - stamps["started_at"])) > 1e-6:
            raise ValueError(
                "timeline subject %s episode duration_seconds %r "
                "inconsistent with started_at/ended_at"
                % (subject, duration))
    for field in ("blocked", "bypassed"):
        if field in episode:
            value = episode[field]
            if isinstance(value, bool) or not isinstance(value, int) \
                    or value < 0:
                raise ValueError(
                    "timeline subject %s episode %s must be an int "
                    ">= 0: %r" % (subject, field, value))
    if "snapshot_states" in episode:
        states = episode["snapshot_states"]
        if not isinstance(states, list) or any(
                state not in SNAPSHOT_STATES for state in states) \
                or len(set(states)) != len(states):
            raise ValueError(
                "timeline subject %s episode snapshot_states must "
                "be a list of known states %s: %r"
                % (subject, list(SNAPSHOT_STATES), states))


def _validate_timeline(timeline):
    if not isinstance(timeline, dict):
        raise ValueError("timeline must be a JSON object")
    if "schema" in timeline and timeline["schema"] != TIMELINE_SCHEMA:
        raise ValueError(
            "timeline schema must be %r: %r"
            % (TIMELINE_SCHEMA, timeline["schema"]))
    subjects = timeline.get("subjects")
    if not isinstance(subjects, list):
        raise ValueError("timeline subjects must be a list")
    if len(subjects) > MAX_SUBJECTS:
        raise ValueError("timeline subjects exceed cap %d" % MAX_SUBJECTS)
    seen = set()
    for item in subjects:
        if not isinstance(item, dict):
            raise ValueError(
                "timeline subject entry malformed: %r" % (item,))
        subject = _clean_id(item.get("subject"))
        if subject is None:
            raise ValueError(
                "timeline subject must be a non-empty unpadded "
                "string: %r" % (item.get("subject"),))
        if subject in seen:
            # Duplicates planned the same restart twice under one
            # fingerprint (M87).
            raise ValueError(
                "timeline subject duplicated: %s" % subject)
        seen.add(subject)
        decision = item.get("current_decision")
        if decision is not None and decision not in DECISIONS:
            raise ValueError(
                "timeline subject %s current_decision invalid: %r"
                % (subject, decision))
        episodes = item.get("pause_episodes", [])
        if not isinstance(episodes, list):
            raise ValueError(
                "timeline subject %s pause_episodes must be a list"
                % subject)
        if len(episodes) > MAX_EPISODES_PER_SUBJECT:
            raise ValueError(
                "timeline subject %s pause_episodes exceed cap %d"
                % (subject, MAX_EPISODES_PER_SUBJECT))
        for episode in episodes:
            _validate_episode(subject, episode)
    return subjects


def _validate_work_items(work_items):
    if work_items is None:
        return []
    if not isinstance(work_items, list):
        raise ValueError("work_items must be a list")
    if len(work_items) > MAX_WORK_ITEMS:
        raise ValueError("work_items exceed cap %d" % MAX_WORK_ITEMS)
    seen = set()
    for item in work_items:
        if not isinstance(item, dict):
            raise ValueError("work item malformed: %r" % (item,))
        subject = _clean_id(item.get("subject"))
        item_id = _clean_id(item.get("id"))
        if subject is None or item_id is None:
            raise ValueError(
                "work item subject/id must be non-empty unpadded "
                "strings: %r" % (item,))
        if (subject, item_id) in seen:
            # Duplicates planned the same reschedule twice under
            # one fingerprint (M87).
            raise ValueError(
                "work item duplicated: %s %s" % (subject, item_id))
        seen.add((subject, item_id))
        if item.get("submission_state") not in (
                "unsent", "uncertain", "in_flight", "sent"):
            raise ValueError(
                "work item %s submission_state invalid: %r"
                % (item["id"], item.get("submission_state")))
    return work_items


def _prior_fingerprints(prior_actions):
    """Map fingerprint -> latest planned/executed epoch from prior plans."""
    latest = {}
    if prior_actions is None:
        return latest
    if not isinstance(prior_actions, list):
        raise ValueError("prior_actions must be a list")
    if len(prior_actions) > MAX_PRIOR_ACTIONS:
        raise ValueError("prior_actions exceed cap %d" % MAX_PRIOR_ACTIONS)
    for entry in prior_actions:
        if not isinstance(entry, dict):
            raise ValueError("prior action malformed: %r" % (entry,))
        fingerprint = _clean_id(entry.get("fingerprint"))
        if fingerprint is None:
            raise ValueError(
                "prior action fingerprint must be a non-empty "
                "unpadded string: %r" % (entry.get("fingerprint"),))
        stamps = {}
        for field in ("executed_at", "planned_at"):
            if entry.get(field) is not None:
                stamp = _epoch(entry[field])
                if stamp is None:
                    # A NaN planned_at made the cooldown comparison
                    # false and the action was re-planned (M87).
                    raise ValueError(
                        "prior action %s %s must be a finite epoch "
                        ">= 0: %r" % (fingerprint, field, entry[field]))
                stamps[field] = stamp
        ts = stamps.get("executed_at", stamps.get("planned_at"))
        if ts is None:
            raise ValueError(
                "prior action %s has no planned_at/executed_at"
                % fingerprint)
        if fingerprint not in latest or ts > latest[fingerprint]:
            latest[fingerprint] = ts
    return latest


def _candidates(subjects, work_items, allowed):
    """Yield (candidate, skipped) lists before cooldown/budget bounds."""
    candidates = []
    skipped = []
    by_subject = {item["subject"]: item for item in subjects}

    for item in subjects:
        subject = item["subject"]
        episodes = item.get("pause_episodes") or []
        open_episodes = [e for e in episodes
                         if isinstance(e, dict) and e.get("open")]
        drained = any(
            "drained" in (e.get("snapshot_states") or [])
            for e in episodes if isinstance(e, dict))

        if "restart_lane" in allowed and open_episodes:
            episode = open_episodes[-1]
            states = episode.get("snapshot_states") or []
            if drained:
                skipped.append({
                    "subject": subject, "action": "restart_lane",
                    "reason": "manual drain in effect; never planned, "
                              "drain never cleared here",
                })
            elif not subject.startswith("lane:"):
                skipped.append({
                    "subject": subject, "action": "restart_lane",
                    "reason": "subject is not a lane",
                })
            elif item.get("current_decision") != "pause_new":
                skipped.append({
                    "subject": subject, "action": "restart_lane",
                    "reason": "current decision is not pause_new",
                })
            elif "down" not in states:
                skipped.append({
                    "subject": subject, "action": "restart_lane",
                    "reason": "open episode snapshot states %r do not "
                              "include down" % (states,),
                })
            else:
                candidates.append({
                    "subject": subject,
                    "action": "restart_lane",
                    "fingerprint": _fingerprint(
                        subject, "restart_lane", episode.get("started_at")),
                    "reason": "lane down with open pause episode since %s; "
                              "%d dispatch(es) blocked meanwhile"
                              % (episode.get("started_at"),
                                 episode.get("blocked") or 0),
                    "evidence": {
                        "episode_started_at": episode.get("started_at"),
                        "snapshot_states": list(states),
                        "blocked": episode.get("blocked") or 0,
                        "bypassed": episode.get("bypassed") or 0,
                    },
                })

        if "reschedule_unsent" in allowed and \
                item.get("current_decision") == "allow":
            for episode in episodes:
                if not isinstance(episode, dict) or episode.get("open"):
                    continue
                blocked = episode.get("blocked") or 0
                if blocked <= 0:
                    continue
                candidates.append({
                    "subject": subject,
                    "action": "reschedule_unsent",
                    "fingerprint": _fingerprint(
                        subject, "reschedule_unsent",
                        episode.get("started_at")),
                    "reason": "%d dispatch(es) blocked during pause "
                              "episode %s..%s were never sent and the "
                              "subject has recovered"
                              % (blocked, episode.get("started_at"),
                                 episode.get("ended_at")),
                    "evidence": {
                        "episode_started_at": episode.get("started_at"),
                        "episode_ended_at": episode.get("ended_at"),
                        "blocked": blocked,
                    },
                })

    for work in work_items:
        subject = work["subject"]
        state = work["submission_state"]
        if state in ("uncertain", "in_flight"):
            skipped.append({
                "subject": subject, "action": "reschedule_unsent",
                "work_item": work["id"],
                "reason": "submission_state %s; never rescheduled" % state,
            })
            continue
        if state != "unsent" or "reschedule_unsent" not in allowed:
            continue
        item = by_subject.get(subject)
        if item is None:
            skipped.append({
                "subject": subject, "action": "reschedule_unsent",
                "work_item": work["id"],
                "reason": "unknown subject; not in timeline",
            })
            continue
        if item.get("current_decision") != "allow":
            skipped.append({
                "subject": subject, "action": "reschedule_unsent",
                "work_item": work["id"],
                "reason": "subject current decision is %r, not allow"
                          % (item.get("current_decision"),),
            })
            continue
        candidates.append({
            "subject": subject,
            "action": "reschedule_unsent",
            "fingerprint": _fingerprint(
                subject, "reschedule_unsent", "work:%s" % work["id"]),
            "reason": "work item %s provably unsent and subject "
                      "currently allowed" % work["id"],
            "evidence": {"work_item": work["id"],
                         "submission_state": "unsent"},
        })

    candidates.sort(key=lambda c: (c["subject"], c["action"],
                                   c["fingerprint"]))
    return candidates, skipped


def plan_recovery(timeline, policy=None, now=None, prior_actions=None,
                  work_items=None):
    """Build a bounded recovery action plan. Pure; executes nothing.

    ``policy=None`` is the opt-in default: an empty plan. Malformed
    input raises ``ValueError`` (fail loud).
    """
    if now is None:
        now = time.time()
    now = _epoch(now)
    if now is None:
        raise ValueError("now must be a finite epoch >= 0")
    subjects = _validate_timeline(timeline)
    items = _validate_work_items(work_items)
    prior = _prior_fingerprints(prior_actions)

    if policy is None:
        return {
            "schema": SCHEMA,
            "generated_at": now,
            "policy": None,
            "actions": [],
            "skipped": [],
            "truncated": 0,
            "counts": {"candidates": 0, "planned": 0, "skipped": 0},
            "note": "no policy configured; opt-in planner emits no "
                    "actions by default",
        }
    merged = merge_policy(policy)
    candidates, skipped = _candidates(subjects, items,
                                      merged["allowed_actions"])

    actions = []
    per_subject = {}
    truncated = 0
    for candidate in candidates:
        fingerprint = candidate["fingerprint"]
        last = prior.get(fingerprint)
        if last is not None and now - last < merged["cooldown_s"]:
            skipped.append({
                "subject": candidate["subject"],
                "action": candidate["action"],
                "fingerprint": fingerprint,
                "reason": "same fingerprint planned %.0fs ago, inside "
                          "cooldown %.0fs" % (now - last,
                                               merged["cooldown_s"]),
            })
            continue
        if per_subject.get(candidate["subject"], 0) >= \
                merged["per_subject_cap"]:
            truncated += 1
            skipped.append({
                "subject": candidate["subject"],
                "action": candidate["action"],
                "fingerprint": fingerprint,
                "reason": "per_subject_cap %d reached"
                          % merged["per_subject_cap"],
            })
            continue
        if len(actions) >= merged["max_actions"]:
            truncated += 1
            skipped.append({
                "subject": candidate["subject"],
                "action": candidate["action"],
                "fingerprint": fingerprint,
                "reason": "max_actions budget %d exhausted"
                          % merged["max_actions"],
            })
            continue
        per_subject[candidate["subject"]] = \
            per_subject.get(candidate["subject"], 0) + 1
        planned = dict(candidate)
        planned["planned_at"] = now
        actions.append(planned)

    return {
        "schema": SCHEMA,
        "generated_at": now,
        "policy": merged,
        "actions": actions,
        "skipped": skipped,
        "truncated": truncated,
        "counts": {"candidates": len(candidates),
                   "planned": len(actions),
                   "skipped": len(skipped)},
    }


def _load_json(path, what):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Guardian stage 7 recovery planner (plan-only, "
                    "executes nothing)")
    parser.add_argument("--timeline", required=True,
                        help="M47 timeline JSON path")
    parser.add_argument("--policy",
                        help="explicit recovery policy JSON (optional; "
                             "without it the plan is empty)")
    parser.add_argument("--prior",
                        help="prior actions JSON list for cooldown dedup")
    parser.add_argument("--work-items",
                        help="work items JSON list with submission_state")
    parser.add_argument("--now", type=float,
                        help="epoch seconds override (testing)")
    parser.add_argument("--dry-run", action="store_true",
                        help="accepted for contract clarity; this tool "
                             "only ever plans, never executes")
    parser.add_argument("--out", help="also write the plan JSON here")
    args = parser.parse_args(argv)

    try:
        timeline = _load_json(args.timeline, "timeline")
        policy = _load_json(args.policy, "policy") if args.policy else None
        prior = _load_json(args.prior, "prior") if args.prior else None
        items = _load_json(args.work_items, "work-items") \
            if args.work_items else None
        plan = plan_recovery(timeline, policy=policy, now=args.now,
                             prior_actions=prior, work_items=items)
    except (OSError, ValueError) as error:
        print(json.dumps({"schema": SCHEMA, "error": str(error)},
                         sort_keys=True))
        return 2
    text = json.dumps(plan, indent=2, sort_keys=True)
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(text + "\n")
        except OSError as error:
            print(json.dumps({"schema": SCHEMA, "error": str(error)},
                             sort_keys=True))
            return 2
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
