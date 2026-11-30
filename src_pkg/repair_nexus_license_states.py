"""Repair verified license preferences on candidates already created in Nexus.

Run from src_pkg in the deployed backend environment. The default is read-only:
    python repair_nexus_license_states.py 2839 2840
Add --apply to update only candidates with a verified, current license profile.
"""
from __future__ import annotations

import argparse

from sourcing import license_discovery, nexus_delivery, nexus_sync, store


def repair(candidate_ids: list[int], *, apply: bool = False) -> list[dict]:
    results = []
    for candidate_id in candidate_ids:
        candidate = store.get_candidate(candidate_id)
        deliveries = store.list_nexus_deliveries(candidate_id)
        delivery = next(
            (row for row in reversed(deliveries) if row.get("nexus_candidate_id")), None,
        )
        result = {"candidate_id": candidate_id, "status": "skipped"}
        results.append(result)
        if not candidate or not delivery:
            result["reason"] = "candidate_or_nexus_link_missing"
            continue
        nexus_id = str(delivery["nexus_candidate_id"])
        evidence, diagnostics = license_discovery.discover_with_diagnostics(candidate)
        states = nexus_sync._current_license_states(candidate) or evidence.get("states", [])
        result.update({
            "nexus_candidate_id": nexus_id,
            "states": states,
            "diagnostics": diagnostics,
        })
        if not states:
            result["reason"] = "no_verified_current_license"
            continue
        if not apply:
            result["status"] = "ready"
            continue
        settings = nexus_delivery._delivery_settings(str(delivery.get("requested_by") or ""))
        if not settings.enabled:
            result["reason"] = "nexus_connection_unavailable"
            continue
        client = nexus_sync.NexusClient(settings)
        try:
            changed = nexus_sync._update_preferred_license_states(
                client, nexus_id, {"current_license_states": states},
            )
            result["status"] = "updated" if changed else "already_set"
        except nexus_sync.NexusDeliveryError as exc:
            result["reason"] = exc.code
        finally:
            client.close()
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate_ids", nargs="+", type=int)
    parser.add_argument("--apply", action="store_true", help="Write verified states to Nexus")
    args = parser.parse_args()
    for result in repair(args.candidate_ids, apply=args.apply):
        print(result)


if __name__ == "__main__":
    main()
