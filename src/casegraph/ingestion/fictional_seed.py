"""Deterministic seed extractions for the FICTIONAL Port Meridian fixture (for offline tests & stub demo)."""

from __future__ import annotations

from typing import Any


def fictional_seed_extractions() -> dict[str, dict[str, Any]]:
    return {
        "https://fictional.example.invalid/meridian-port/authority-bulletin-01": {
            "entities": [
                {"type": "Product", "name": "Gantry Crane 4"},
                {"type": "Location", "name": "Port Meridian"},
                {"type": "Organization", "name": "Meridian Port Authority"},
                {"type": "Organization", "name": "Harbour Police"},
            ],
            "relations": [
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "LOCATED_IN",
                    "object_type": "Location",
                    "object_name": "Port Meridian",
                    "event_time": "2026-11-04T06:15:00Z",
                    "quote": "Gantry Crane 4 collapsed at Berth 7 of Port Meridian during overnight unloading.",
                }
            ],
            "claims": [
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "damaged_containers_count",
                    "slot_type": "numeric",
                    "value_raw": "14 shipping containers",
                    "value_norm": "14:containers",
                    "attributed_to": "Meridian Port Authority",
                    "quote": "The Meridian Port Authority reported that 14 shipping containers were damaged",
                    "event_time": "2026-11-04T06:15:00Z",
                    "time_precision": "exact",
                    "confidence": 0.95,
                },
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "estimated_loss",
                    "slot_type": "numeric",
                    "value_raw": "$4.2 million",
                    "value_norm": "usd:4.2e+06",
                    "attributed_to": "Meridian Port Authority",
                    "quote": "estimated initial structural damages at $4.2 million.",
                    "event_time": "2026-11-04T06:15:00Z",
                    "time_precision": "exact",
                    "confidence": 0.9,
                },
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "collapse_time",
                    "slot_type": "temporal",
                    "value_raw": "2026-11-04T06:15:00Z",
                    "value_norm": "2026-11-04T06:15:00Z",
                    "attributed_to": "Meridian Port Authority",
                    "quote": "At 2026-11-04T06:15:00Z, Gantry Crane 4 collapsed at Berth 7 of Port Meridian",
                    "event_time": "2026-11-04T06:15:00Z",
                    "time_precision": "exact",
                    "confidence": 0.95,
                },
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "reported_cause_and_cargo",
                    "slot_type": "attribution",
                    "value_raw": "mechanical winch brake failure; no hazardous cargo",
                    "value_norm": "mechanical winch brake failure; no hazardous cargo",
                    "attributed_to": "Harbour Police",
                    "quote": "Harbour Police stated that preliminary inspection pointed to a mechanical winch brake failure and confirmed that no hazardous cargo was aboard the berth.",
                    "event_time": "2026-11-04T06:15:00Z",
                    "time_precision": "exact",
                    "confidence": 0.92,
                },
            ],
        },
        "https://fictional.example.invalid/wire/meridian-crane-origin": {
            "entities": [
                {"type": "Location", "name": "Port Meridian"},
                {"type": "Product", "name": "Gantry Crane 4"},
            ],
            "relations": [],
            "claims": [
                {
                    "subject_type": "Location",
                    "subject_name": "Port Meridian",
                    "predicate": "berth_capacity",
                    "slot_type": "numeric",
                    "value_raw": "twelve deep-water berths",
                    "value_norm": "12:berths",
                    "attributed_to": "Meridian Wire",
                    "quote": "Port Meridian operates twelve deep-water berths",
                    "event_time": "2026-11-04",
                    "time_precision": "day",
                    "confidence": 0.95,
                }
            ],
        },
        "https://fictional.example.invalid/coastal-daily/meridian-crane-copy": {
            "entities": [{"type": "Location", "name": "Port Meridian"}],
            "relations": [],
            "claims": [
                {
                    "subject_type": "Location",
                    "subject_name": "Port Meridian",
                    "predicate": "berth_capacity",
                    "slot_type": "numeric",
                    "value_raw": "twelve deep-water berths",
                    "value_norm": "12:berths",
                    "attributed_to": "Coastal Daily",
                    "quote": "Port Meridian operates twelve deep-water berths",
                    "event_time": "2026-11-04",
                    "time_precision": "day",
                    "confidence": 0.95,
                }
            ],
        },
        "https://fictional.example.invalid/regional-herald/meridian-crane-copy": {
            "entities": [{"type": "Location", "name": "Port Meridian"}],
            "relations": [],
            "claims": [
                {
                    "subject_type": "Location",
                    "subject_name": "Port Meridian",
                    "predicate": "berth_capacity",
                    "slot_type": "numeric",
                    "value_raw": "twelve deep-water berths",
                    "value_norm": "12:berths",
                    "attributed_to": "Regional Herald",
                    "quote": "Port Meridian operates twelve deep-water berths",
                    "event_time": "2026-11-04",
                    "time_precision": "day",
                    "confidence": 0.95,
                }
            ],
        },
        "https://fictional.example.invalid/maritime-gazette/union-tally-02": {
            "entities": [
                {"type": "Product", "name": "Gantry Crane 4"},
                {"type": "Organization", "name": "Harbor Logistics Union"},
            ],
            "relations": [
                {
                    "subject_type": "Organization",
                    "subject_name": "Harbor Logistics Union",
                    "predicate": "ANNOUNCED",
                    "object_type": "Product",
                    "object_name": "Gantry Crane 4",
                    "event_time": "2026-11-04T07:40:00Z",
                    "quote": "the Harbor Logistics Union reported that 23 shipping containers were damaged in the Gantry Crane 4 collapse",
                }
            ],
            "claims": [
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "damaged_containers_count",
                    "slot_type": "numeric",
                    "value_raw": "23 shipping containers",
                    "value_norm": "23:containers",
                    "attributed_to": "Harbor Logistics Union",
                    "quote": "Harbor Logistics Union reported that 23 shipping containers were damaged",
                    "event_time": "2026-11-04T07:40:00Z",
                    "time_precision": "exact",
                    "confidence": 0.93,
                },
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "estimated_loss",
                    "slot_type": "numeric",
                    "value_raw": "$7.8 million",
                    "value_norm": "usd:7.8e+06",
                    "attributed_to": "Harbor Logistics Union",
                    "quote": "placed early repair estimates at $7.8 million.",
                    "event_time": "2026-11-04T07:40:00Z",
                    "time_precision": "exact",
                    "confidence": 0.9,
                },
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "collapse_time",
                    "slot_type": "temporal",
                    "value_raw": "2026-11-04T07:40:00Z",
                    "value_norm": "2026-11-04T07:40:00Z",
                    "attributed_to": "Harbor Logistics Union",
                    "quote": "logged the collapse timestamp at 2026-11-04T07:40:00Z",
                    "event_time": "2026-11-04T07:40:00Z",
                    "time_precision": "exact",
                    "confidence": 0.92,
                },
            ],
        },
        "https://fictional.example.invalid/harbor-chronicle/operator-witness-03": {
            "entities": [{"type": "Product", "name": "Gantry Crane 4"}],
            "relations": [],
            "claims": [
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "reported_cause_and_cargo",
                    "slot_type": "attribution",
                    "value_raw": "55-knot crosswind gusts; two dockside drums leaking solvent",
                    "value_norm": "55-knot crosswind gusts; two dockside drums leaking solvent",
                    "attributed_to": "Eyewitness crane operator",
                    "quote": "sudden 55-knot crosswind gusts struck Gantry Crane 4 before the boom gave way. The eyewitness also stated that two dockside drums were leaking solvent near the collapsed trolley, contradicting Harbour Police assurances that no hazardous cargo was present.",
                    "event_time": "2026-11-04",
                    "time_precision": "day",
                    "confidence": 0.91,
                }
            ],
        },
        "https://fictional.example.invalid/trade-ledger/insurer-corroboration-04": {
            "entities": [
                {"type": "Location", "name": "Port Meridian"},
                {"type": "Organization", "name": "Bluewater Maritime Insurance"},
                {"type": "Organization", "name": "Capstone Marine Surveyors"},
            ],
            "relations": [
                {
                    "subject_type": "Organization",
                    "subject_name": "Bluewater Maritime Insurance",
                    "predicate": "PARTNERED_WITH",
                    "object_type": "Organization",
                    "object_name": "Capstone Marine Surveyors",
                    "event_time": "2026-11-05",
                    "quote": "Bluewater Maritime Insurance appointed Capstone Marine Surveyors to oversee the Berth 7 hull and cargo claim.",
                }
            ],
            "claims": [
                {
                    "subject_type": "Location",
                    "subject_name": "Port Meridian",
                    "predicate": "berth_capacity",
                    "slot_type": "numeric",
                    "value_raw": "twelve deep-water berths",
                    "value_norm": "12:berths",
                    "attributed_to": "Bluewater Maritime Insurance",
                    "quote": "Port Meridian operates twelve deep-water berths",
                    "event_time": "2026-11-05",
                    "time_precision": "day",
                    "confidence": 0.95,
                }
            ],
        },
        "https://fictional.example.invalid/meridian-port/correction-bulletin-05": {
            "entities": [
                {"type": "Product", "name": "Gantry Crane 4"},
                {"type": "Organization", "name": "Meridian Port Authority"},
            ],
            "relations": [],
            "claims": [
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "damaged_containers_count",
                    "slot_type": "numeric",
                    "value_raw": "19 shipping containers",
                    "value_norm": "19:containers",
                    "attributed_to": "Meridian Port Authority",
                    "quote": "Correction: An earlier Meridian Port Authority bulletin stated that 14 shipping containers were damaged at Berth 7; a verified manifest reconciliation today shows 19 shipping containers were damaged.",
                    "event_time": "2026-11-06",
                    "time_precision": "day",
                    "confidence": 0.96,
                }
            ],
        },
        "https://fictional.example.invalid/capstone/engineering-note-06": {
            "entities": [
                {"type": "Organization", "name": "Capstone Marine Surveyors"},
                {"type": "Organization", "name": "Northstar Rail Engineering"},
                {"type": "Product", "name": "Gantry Crane 4"},
            ],
            "relations": [
                {
                    "subject_type": "Organization",
                    "subject_name": "Capstone Marine Surveyors",
                    "predicate": "PARTNERED_WITH",
                    "object_type": "Organization",
                    "object_name": "Northstar Rail Engineering",
                    "event_time": "2026-11-05",
                    "quote": "Capstone Marine Surveyors partnered with Northstar Rail Engineering to test alloy samples from the failed winch assembly.",
                }
            ],
            "claims": [
                {
                    "subject_type": "Product",
                    "subject_name": "Gantry Crane 4",
                    "predicate": "inspection_date",
                    "slot_type": "temporal",
                    "value_raw": "yesterday's inspection",
                    "value_norm": "2026-11-05",
                    "attributed_to": "Capstone Marine Surveyors",
                    "quote": "Capstone Marine Surveyors reported yesterday's inspection of Gantry Crane 4 found sheared tie-down bolts on the seaside rail bogie.",
                    "event_time": "2026-11-05",
                    "time_precision": "day",
                    "confidence": 0.9,
                }
            ],
        },
        "https://fictional.example.invalid/northstar/alloy-dispatch-07": {
            "entities": [
                {"type": "Organization", "name": "Northstar Rail Engineering"},
                {"type": "Product", "name": "Gantry Crane 4"},
            ],
            "relations": [],
            "claims": [],
        },
    }

