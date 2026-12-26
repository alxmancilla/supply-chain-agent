"""Deterministic healthcare-distribution seed shared by all agents.

Reference collections (products, suppliers, carriers, knowledge…) are upserted on every run so
content changes propagate. Operational collections (inventory, alerts, returns, memories…) are
inserted only when missing, so restarting the stack never wipes demo progress. ``reset=True``
deletes the realm's operational data first.
"""

from datetime import timedelta
from typing import Any

from pymongo.database import Database

from supply_chain_agent.core.db import C
from supply_chain_agent.core.procedures import rule_id_for
from supply_chain_agent.core.settings import Settings
from supply_chain_agent.core.time import event, utcnow
from supply_chain_agent.domain.model import AGENT_REORDER, AGENT_RESOLUTION, AGENT_RETURNS

PRODUCTS = [
    ("NDC-1043", "Carboplatin 450 mg/45 mL injection", "pharmaceutical", 85.0, False),
    ("NDC-2201", "Vancomycin 1 g vial", "pharmaceutical", 12.0, False),
    ("NDC-7781", "Heparin 5,000 units/mL vial", "pharmaceutical", 9.0, False),
    ("COLD-2048", "Insulin glargine 100 units/mL pen, 5-pack", "cold_chain", 240.0, True),
    ("COLD-5120", "Pediatric vaccine, single-dose vial", "cold_chain", 95.0, True),
    ("MED-3110", "Sterile surgical gloves size 7, box of 50", "medical_surgical", 18.0, False),
    ("MED-3017", "IV administration set, 15 drops/mL", "medical_surgical", 6.5, False),
    ("MED-0084", "Absorbable suture kit 3-0", "medical_surgical", 14.0, False),
    ("PPE-0410", "N95 respirator, box of 20", "ppe", 22.0, False),
    ("LAB-0331", "Rapid influenza A/B test kit, 25 tests", "laboratory", 160.0, False),
]

DCS = [
    ("DC-TX", "Dallas distribution center", "TX"),
    ("DC-AZ", "Phoenix distribution center", "AZ"),
    ("DC-CA", "Ontario distribution center", "CA"),
    ("DC-OH", "Columbus distribution center", "OH"),
]

# supplier_id, name, state, fda_registered, scorecard(fill, on_time, quality, defect), notes, offers
SUPPLIERS: list[tuple[str, str, str, bool, tuple[float, float, float, float], str, list[tuple]]] = [
    ("SUP-ONC", "OncoPharm Labs", "TX", True, (91, 82, 4.2, 0.8),
     "Sole contracted oncology injectables manufacturer; currently on allocation at 70% of contract volume.",
     [("NDC-1043", 78.0, 6, 50)]),
    ("SUP-MER", "Meridian Generics", "TX", True, (95, 93, 4.5, 0.5),
     "Generic injectables; approved alternate source for carboplatin with pharmacy approval.",
     [("NDC-1043", 81.5, 4, 40), ("NDC-2201", 10.8, 5, 100), ("NDC-7781", 7.9, 5, 200)]),
    ("SUP-COLD", "PolarBio Pharma", "TX", True, (88, 79, 3.6, 2.4),
     "Refrigerated biologics and insulin; open CAPA for repeated temperature excursions on lot shipments.",
     [("COLD-2048", 221.0, 5, 20), ("COLD-5120", 88.0, 7, 50)]),
    ("SUP-FROST", "Frost Therapeutics", "CA", True, (97, 95, 4.7, 0.3),
     "Cold-chain specialist with validated shippers and real-time temperature telemetry.",
     [("COLD-2048", 232.0, 4, 20)]),
    ("SUP-STER", "Sterion Medical", "AZ", True, (96, 94, 4.6, 0.4),
     "Med-surg consumables: gloves, IV sets, suture kits. ISO 13485 certified.",
     [("MED-3110", 16.2, 3, 100), ("MED-3017", 5.6, 3, 500), ("MED-0084", 12.1, 4, 100)]),
    ("SUP-VALU", "Value Surgical Imports", "CA", False, (84, 76, 3.4, 3.1),
     "Low-cost imported med-surg and PPE; longer lead times; not FDA registered for drugs or diagnostics.",
     [("MED-3017", 4.4, 9, 1000), ("MED-3110", 13.0, 10, 200), ("PPE-0410", 15.5, 12, 200)]),
    ("SUP-SHLD", "ShieldWorks PPE", "OH", True, (93, 90, 4.3, 0.9),
     "NIOSH-approved respirators and PPE.", [("PPE-0410", 19.8, 5, 100)]),
    ("SUP-CLAR", "Clarity Diagnostics", "AZ", True, (95, 92, 4.5, 0.6),
     "CLIA-waived rapid diagnostic test kits, FDA registered.", [("LAB-0331", 142.0, 4, 20)]),
    ("SUP-QTG", "QuickTest Global", "CA", False, (82, 71, 3.1, 4.0),
     "Discount rapid test kits; not FDA registered.", [("LAB-0331", 99.0, 8, 50)]),
    ("SUP-GEN", "Generic Health Supply", "OH", True, (90, 88, 4.0, 1.1),
     "Broad-line generic pharmaceuticals and med-surg.",
     [("NDC-2201", 11.5, 6, 100), ("NDC-7781", 8.4, 6, 200), ("MED-0084", 12.9, 6, 100)]),
]

# product_id, dc_id, on_hand, on_order, reorder_point, safety_stock, daily_use
INVENTORY = [
    ("NDC-1043", "DC-AZ", 120, 300, 260, 120, 32),
    ("NDC-1043", "DC-TX", 620, 0, 260, 120, 30),
    ("COLD-2048", "DC-CA", 90, 240, 180, 80, 24),
    ("COLD-2048", "DC-TX", 410, 0, 180, 80, 22),
    ("COLD-5120", "DC-TX", 300, 0, 150, 60, 12),
    ("MED-3110", "DC-CA", 900, 1200, 1000, 400, 140),
    ("MED-3017", "DC-TX", 420, 0, 1200, 500, 210),
    ("MED-3017", "DC-OH", 2600, 0, 1500, 600, 180),
    ("MED-0084", "DC-TX", 520, 0, 400, 150, 45),
    ("NDC-2201", "DC-OH", 1300, 0, 600, 250, 70),
    ("NDC-7781", "DC-TX", 2100, 0, 900, 300, 95),
    ("PPE-0410", "DC-CA", 700, 0, 500, 200, 60),
    ("LAB-0331", "DC-TX", 35, 0, 120, 40, 18),
]

CARRIERS = [
    ("CAR-A", "Lone Star Medical Freight", "premium", True, ["reefer", "dry_van", "sprinter"]),
    ("CAR-B", "Desert Express Logistics", "standard", False, ["dry_van"]),
    ("CAR-C", "Pacific Cold Line", "premium", True, ["reefer"]),
]

LANES = [
    ("TX-AZ", "TX", "AZ", 1065), ("TX-CA", "TX", "CA", 1430), ("AZ-CA", "AZ", "CA", 370),
    ("TX-TX", "TX", "TX", 240), ("TX-NM", "TX", "NM", 640), ("OH-TX", "OH", "TX", 1050),
    ("CA-AZ", "CA", "AZ", 370),
]

# carrier_id, lane_id, transit_hours, surcharge_rate, max_weight_lb, base_rate_usd, priority, source_doc
CARRIER_LANES = [
    ("CAR-A", "TX-AZ", 24, 0.18, 30000, 900, 1, "RG-TX-AZ"),
    ("CAR-B", "TX-AZ", 36, 0.00, 15000, 650, 2, "RG-TX-AZ"),
    ("CAR-A", "TX-CA", 36, 0.22, 30000, 1300, 2, "RG-TX-CA"),
    ("CAR-C", "TX-CA", 30, 0.25, 24000, 1450, 1, "RG-TX-CA"),
    ("CAR-B", "AZ-CA", 20, 0.05, 15000, 420, 1, "RG-AZ-CA"),
    ("CAR-C", "AZ-CA", 14, 0.20, 24000, 610, 2, "RG-AZ-CA"),
    ("CAR-A", "TX-TX", 8, 0.10, 30000, 300, 1, "RG-TX-AZ"),
    ("CAR-A", "TX-NM", 18, 0.15, 30000, 700, 1, "RG-TX-AZ"),
    ("CAR-B", "TX-NM", 22, 0.00, 15000, 480, 2, "RG-TX-AZ"),
    ("CAR-A", "OH-TX", 30, 0.15, 30000, 1000, 1, "RG-TX-AZ"),
    ("CAR-C", "CA-AZ", 14, 0.20, 24000, 610, 1, "RG-AZ-CA"),
]

KNOWLEDGE = [
    ("SOP-EXP-01", "sop", "Expedite approval SOP",
     "Expedite inbound shipments of patient-critical products (oncology, cold chain) when days of supply at the "
     "receiving DC fall below the remaining transit time plus two days. Use a premium carrier when the delay is two "
     "days or more. Any expedite above $5,000 requires operations director approval. Cold-chain product may only "
     "move on cold-chain certified carriers with validated reefer equipment. Record the rationale and the source "
     "documents used for every expedite decision."),
    ("SUP-ONC-MSA", "contract", "OncoPharm master supply agreement",
     "During a declared allocation, OncoPharm Labs (SUP-ONC) ships at most 70% of contracted volume for NDC-1043 "
     "carboplatin. The distributor may source the shortfall from an approved alternate (Meridian Generics, SUP-MER) "
     "after pharmacy approval, without penalty. Allocation notices must be acknowledged within 24 hours."),
    ("REDIST-NDC-1043", "playbook", "Inter-DC redistribution playbook",
     "Before expediting, check whether another DC holds more than 14 days of supply. If so, propose an inter-DC "
     "transfer of the surplus above 14 days. DC-TX to DC-AZ transfers move on lane TX-AZ; DC-TX to DC-CA on TX-CA. "
     "Transfers of oncology product keep lot traceability and require a transfer record per lot."),
    ("SOP-COLD-17", "sop", "Cold-chain temperature excursion SOP",
     "On a temperature excursion, quarantine the product immediately and review the data logger. Refrigerated "
     "product exposed above 8 °C for more than 2 hours cannot be released. Excursions caused by the manufacturer's "
     "shipper are returned to the manufacturer for full credit; distributor-caused excursions are destroyed through "
     "the reverse distributor. QA must sign off before any release."),
    ("SOP-BUF-04", "sop", "Safety stock buffers",
     "Patient-critical SKUs keep a safety stock of at least five days of average daily use at every DC that serves "
     "hospitals. When consumption trends up by more than 10% over two weeks, raise the reorder point by the same "
     "percentage at the next planning cycle."),
    ("SUP-COLD-QA", "supplier_quality", "PolarBio Pharma CAPA notice",
     "PolarBio Pharma (SUP-COLD) has an open corrective action for repeated temperature excursions on lot "
     "L-2048-07 of COLD-2048 insulin glargine. Excursion returns on this lot are manufacturer-caused and qualify "
     "for return to manufacturer with full credit. Frost Therapeutics (SUP-FROST) is the qualified alternate."),
    ("RG-TX-AZ", "route_guide", "Route guide TX-AZ",
     "Lane TX-AZ: Carrier A (Lone Star Medical Freight) is primary with 24-hour transit, an 18% expedite surcharge "
     "and reefer capacity up to 30,000 lb. Carrier B (Desert Express) is secondary with 36-hour transit and no "
     "surcharge, dry van only, up to 15,000 lb. Carrier A also serves TX-TX, TX-NM and OH-TX."),
    ("RG-TX-CA", "route_guide", "Route guide TX-CA",
     "Lane TX-CA: Carrier C (Pacific Cold Line) is primary for cold chain with 30-hour transit and a 25% surcharge. "
     "Carrier A is secondary with 36-hour transit and a 22% surcharge. Carrier B does not serve TX-CA."),
    ("RG-AZ-CA", "route_guide", "Route guide AZ-CA",
     "Lane AZ-CA: Carrier B is primary for dry freight with 20-hour transit and a 5% surcharge. Carrier C covers "
     "refrigerated freight with 14-hour transit and a 20% surcharge."),
    ("POL-RET-01", "policy", "Customer returns policy",
     "Unopened, non-refrigerated product in saleable condition returned within 90 days receives full credit and is "
     "restocked after inspection. Refrigerated product is non-returnable except for distributor-caused damage, "
     "manufacturer excursions or recalls. Product expiring within 6 months is not restocked and goes to the reverse "
     "distributor. Items with unit cost of $25 or less are credited without requiring physical return. Facilities "
     "with three or more returns in 30 days are reviewed by a returns specialist."),
    ("POL-RECALL-02", "policy", "Recall handling policy",
     "For a manufacturer recall, quarantine the affected lot at every DC, notify customers who received it, accept "
     "all customer returns of the lot for full credit, and return the stock to the manufacturer. Never restock "
     "recalled lots."),
    ("POL-REORDER-03", "policy", "Replenishment policy",
     "Reorder when on-hand plus on-order falls below the reorder point. Order at least the coverage gap and respect "
     "supplier minimum order quantities. Pharmaceutical, cold-chain and laboratory products may only be ordered "
     "from FDA-registered suppliers. Orders under $5,000 with high confidence may be auto-approved; all others need "
     "a procurement approver. Expedite when days of stock fall below two."),
]

# return_id, facility, product_id, lot_id, reason_raw, category, decision, disposition, outcome, days_ago, order_value
RETURNS = [
    ("RET-1001", "FAC-201", "COLD-2048", "L-2048-07", "Pens arrived warm, logger shows 11C for 4 hours.",
     "temperature_excursion", "approve_credit", "return_to_manufacturer", "correct", 21, 2400),
    ("RET-1002", "FAC-305", "COLD-2048", "L-2048-07", "Temperature indicator tripped on arrival.",
     "temperature_excursion", "approve_credit", "return_to_manufacturer", "correct", 18, 1200),
    ("RET-1003", "FAC-118", "COLD-2048", "L-2048-07", "Cooler ice packs melted, product warm to touch.",
     "temperature_excursion", "approve_credit", "return_to_manufacturer", "correct", 12, 4800),
    ("RET-1004", "FAC-305", "MED-3110", "L-3110-02", "Ordered size 7, received size 8 gloves.",
     "wrong_item", "approve_replacement", "return_to_stock", "correct", 9, 360),
    ("RET-1005", "FAC-305", "NDC-2201", "L-2201-11", "Overstocked after census dropped, unopened cases.",
     "overstock", "approve_credit", "return_to_stock", None, 4, 1080),
    ("RET-1006", "FAC-412", "NDC-7781", "L-7781-03", "Vials expire in 4 months, too short dated for us.",
     "expired_short_dated", "approve_credit", "reverse_distributor_destroy", "correct", 30, 900),
    ("RET-1007", "FAC-118", "MED-3017", "L-3017-09", "Drip chamber cracked on several IV sets.",
     "defective_device", "approve_credit", "return_to_manufacturer", "correct", 15, 650),
    ("RET-1008", "FAC-201", "MED-3017", "L-3017-09", "Roller clamp does not close, leaking sets.",
     "defective_device", "approve_credit", "return_to_manufacturer", None, 6, 325),
    ("RET-1009", "FAC-520", "NDC-1043", "L-1043-05", "Carton crushed in transit, two vials broken.",
     "damaged_in_transit", "approve_credit", "reverse_distributor_destroy", "correct", 25, 850),
    ("RET-1010", "FAC-118", "COLD-2048", "L-2048-07", "Received warm, frost-free cooler, insulin compromised.",
     "temperature_excursion", "approve_credit", "return_to_manufacturer", None, 3, 2400),
    ("RET-1011", "FAC-412", "PPE-0410", "L-0410-01", "Changed respirator brand, want to return unopened boxes.",
     "overstock", "reject", None, "correct", 40, 440),
    ("RET-1012", "FAC-520", "LAB-0331", "L-0331-04", "Kits failing control line on many tests.",
     "defective_device", "escalate_to_human", None, None, 2, 1600),
]


def _scoped(settings: Settings, doc: dict[str, Any]) -> dict[str, Any]:
    return {"realm_id": settings.realm_id, **doc}


def reference_documents(settings: Settings) -> dict[str, list[tuple[dict[str, Any], dict[str, Any]]]]:
    """(key, document) pairs for collections that are always upserted."""
    r = settings.realm_id
    docs: dict[str, list[tuple[dict, dict]]] = {
        C.PRODUCTS: [({"realm_id": r, "product_id": pid},
                      _scoped(settings, {"product_id": pid, "name": name, "category": cat, "unit_cost": cost,
                                         "cold_chain": cold}))
                     for pid, name, cat, cost, cold in PRODUCTS],
        C.DISTRIBUTION_CENTERS: [({"realm_id": r, "dc_id": dc},
                                  _scoped(settings, {"dc_id": dc, "name": name, "state": st}))
                                 for dc, name, st in DCS],
        C.SUPPLIERS: [],
        C.CARRIERS: [({"realm_id": r, "carrier_id": cid},
                      _scoped(settings, {"carrier_id": cid, "name": name, "tier": tier,
                                         "cold_chain_certified": cold, "equipment": eq}))
                     for cid, name, tier, cold, eq in CARRIERS],
        C.LANES: [({"realm_id": r, "lane_id": lid},
                   _scoped(settings, {"lane_id": lid, "origin_state": o, "dest_state": d, "distance_mi": mi}))
                  for lid, o, d, mi in LANES],
        C.CARRIER_LANES: [({"realm_id": r, "carrier_id": cid, "lane_id": lid},
                           _scoped(settings, {"carrier_id": cid, "lane_id": lid, "transit_hours": th,
                                              "surcharge_rate": sr, "max_weight_lb": mw, "base_rate_usd": br,
                                              "priority": pr, "source_doc": src}))
                          for cid, lid, th, sr, mw, br, pr, src in CARRIER_LANES],
        C.KNOWLEDGE: [({"realm_id": r, "doc_id": did},
                       _scoped(settings, {"doc_id": did, "doc_type": dtype, "source": did, "title": title,
                                          "text": f"{title}. {text}"}))
                      for did, dtype, title, text in KNOWLEDGE],
    }
    for sid, name, state, fda, _scorecard, notes, offers in SUPPLIERS:
        docs[C.SUPPLIERS].append(({"realm_id": r, "supplier_id": sid}, _scoped(settings, {
            "supplier_id": sid, "name": name, "state": state, "fda_registered": fda, "notes": notes,
            "product_ids": [o[0] for o in offers],
            "offers": [{"product_id": p, "unit_price": price, "lead_time_days": lt, "moq": moq}
                       for p, price, lt, moq in offers],
        })))
    return docs


def supplier_scorecards(settings: Settings) -> list[tuple[dict, dict]]:
    """Scorecards are updated by return outcomes, so they are only set on insert."""
    return [({"realm_id": settings.realm_id, "supplier_id": sid},
             {"scorecard": {"fill_rate_pct": fill, "on_time_pct": ontime, "quality_score": quality,
                            "defect_rate_pct": defect}})
            for sid, _n, _s, _f, (fill, ontime, quality, defect), _no, _o in SUPPLIERS]


def operational_documents(settings: Settings) -> dict[str, list[tuple[dict, dict]]]:
    now = utcnow()
    r = settings.realm_id
    products = {p[0]: p for p in PRODUCTS}
    docs: dict[str, list[tuple[dict, dict]]] = {}

    docs[C.INVENTORY] = [
        ({"realm_id": r, "product_id": pid, "dc_id": dc}, _scoped(settings, {
            "product_id": pid, "dc_id": dc, "on_hand": oh, "on_order": oo, "reorder_point": rop,
            "safety_stock": ss, "daily_use": du, "category": products[pid][2], "unit_cost": products[pid][3],
            "updated_at": now,
        }))
        for pid, dc, oh, oo, rop, ss, du in INVENTORY
    ]

    docs[C.PURCHASE_ORDERS] = [
        ({"realm_id": r, "po_id": po}, _scoped(settings, {
            "po_id": po, "product_id": pid, "dc_id": dc, "supplier_id": sid, "quantity": qty,
            "unit_price": price, "total_cost": round(qty * price, 2), "status": status, "source": "seed",
            "created_at": now - timedelta(days=age), "expected_at": now + timedelta(days=eta),
        }))
        for po, pid, dc, sid, qty, price, age, eta, status in [
            ("PO-7781", "NDC-1043", "DC-AZ", "SUP-ONC", 300, 78.0, 6, 3, "in_transit"),
            ("PO-8812", "COLD-2048", "DC-CA", "SUP-COLD", 240, 221.0, 5, 1, "in_transit"),
            ("PO-9120", "MED-3110", "DC-CA", "SUP-STER", 1200, 16.2, 4, 1, "in_transit"),
            # Supplier history behind mem-ep-reorder-med3017; outside the extractor's 30-day window.
            ("PO-6604", "MED-3017", "DC-TX", "SUP-STER", 1800, 5.6, 45, -42, "received"),
        ]
    ]

    docs[C.SHIPMENTS] = [
        ({"realm_id": r, "shipment_id": sh}, _scoped(settings, {
            "shipment_id": sh, "po_id": po, "product_id": pid, "dc_id": dc, "supplier_id": sid, "carrier_id": car,
            "lane_id": lane, "weight_lb": wt, "status": status, "delay_days": delay,
            "eta": now + timedelta(days=eta), "reason": reason, "updated_at": now,
        }))
        for sh, po, pid, dc, sid, car, lane, wt, status, delay, eta, reason in [
            ("SH-1043", "PO-7781", "NDC-1043", "DC-AZ", "SUP-ONC", "CAR-B", "TX-AZ", 1800, "delayed", 3, 3,
             "Manufacturer allocation: OncoPharm shipped 70% and the remainder slipped three days."),
            ("SH-2048", "PO-8812", "COLD-2048", "DC-CA", "SUP-COLD", "CAR-C", "TX-CA", 2600, "temperature_hold", 2, 1,
             "Data logger excursion detected at the cross-dock; load on QA hold."),
            ("SH-3110", "PO-9120", "MED-3110", "DC-CA", "SUP-STER", "CAR-B", "AZ-CA", 5200, "delayed", 1, 1,
             "Weather closure on I-10."),
        ]
    ]

    docs[C.REORDER_ALERTS] = []
    for pid, dc in [("MED-3017", "DC-TX"), ("LAB-0331", "DC-TX")]:
        inv = next(i for i in INVENTORY if i[0] == pid and i[1] == dc)
        _, _, oh, oo, rop, ss, du = inv
        docs[C.REORDER_ALERTS].append(({"realm_id": r, "alert_id": f"ALERT-{pid}-{dc}-seed"}, _scoped(settings, {
            "alert_id": f"ALERT-{pid}-{dc}-seed", "product_id": pid, "dc_id": dc, "on_hand": oh, "on_order": oo,
            "reorder_point": rop, "daily_use": du, "days_of_stock": round(oh / du, 1), "status": "pending",
            "source": "seed", "rejection_count": 0, "error_count": 0, "created_at": now - timedelta(minutes=5),
            "events": [event("pending", "seed", "Below reorder point at seed time")],
        })))

    docs[C.RETURNS] = []
    for rid, fac, pid, lot, reason, cat, decision, disp, outcome, age, value in RETURNS:
        product = products[pid]
        created = now - timedelta(days=age)
        default_status = "disposed" if disp else "approved"
        status = {"escalate_to_human": "escalated", "reject": "rejected"}.get(decision, default_status)
        events = [event("requested", fac, reason, at=created)]
        events.append(event(status, AGENT_RETURNS, f"decision={decision}", at=created + timedelta(minutes=2)))
        docs[C.RETURNS].append(({"realm_id": r, "return_id": rid}, _scoped(settings, {
            "return_id": rid, "facility_id": fac, "order_id": f"SO-{rid[4:]}", "product_id": pid,
            "product_name": product[1], "product_category": product[2], "lot_id": lot,
            "supplier_id": next(s[0] for s in SUPPLIERS if any(o[0] == pid for o in s[6])),
            "reason_raw": reason, "reason_normalized": reason, "category": cat,
            "case_text": f"{product[1]} ({product[2]}), lot {lot}: {reason}",
            "decision": decision, "disposition": disp, "status": status, "outcome": outcome,
            "order_value": value, "unit_cost": product[3], "applied_rule_ids": [], "events": events,
            "created_at": created, "updated_at": created,
        })))

    docs[C.MEMORIES] = [
        ({"realm_id": r, "memory_id": mid}, _scoped(settings, {
            "memory_id": mid, "agent_id": agent, "user_id": settings.user_id if user else None, "kind": kind,
            "content": content, "metadata": meta, "seen_count": 1, "tombstoned": False,
            "created_at": now - timedelta(days=age),
        }))
        for mid, agent, user, kind, content, meta, age in [
            ("mem-pref-premium-onc", AGENT_RESOLUTION, True, "semantic",
             "Planner prefers premium carriers for oncology shipments when the delay is two days or more, "
             "even at higher cost, to protect chemotherapy schedules.", {}, 40),
            ("mem-pref-transfer-first", AGENT_RESOLUTION, True, "semantic",
             "Before paying for an expedite, the planner wants inter-DC transfer options checked first.", {}, 25),
            ("mem-ep-onc-alloc", AGENT_RESOLUTION, True, "episodic",
             "Oncology allocation shortage on NDC-1043 at DC-AZ: transferred 200 units from DC-TX on lane TX-AZ "
             "with Carrier A and sourced the remainder from Meridian Generics. Outcome: no missed infusions.",
             {"product_id": "NDC-1043", "outcome": "success"}, 60),
            ("mem-ep-cold-hold", AGENT_RESOLUTION, True, "episodic",
             "Cold-chain hold on COLD-2048 at DC-CA: quarantined the load, QA rejected it after a 4-hour "
             "excursion, emergency replacement shipped from Frost Therapeutics via Carrier C.",
             {"product_id": "COLD-2048", "outcome": "success"}, 35),
            ("mem-ep-reorder-med3017", AGENT_REORDER, False, "episodic",
             "Reorder MED-3017 at DC-TX: ordered 1,800 units from Sterion Medical (SUP-STER) at $5.60, "
             "approved by procurement. Outcome: received on time, no stockout.",
             {"product_id": "MED-3017", "dc_id": "DC-TX", "supplier_id": "SUP-STER", "outcome": "received"}, 45),
            ("mem-ep-reorder-lab0331", AGENT_REORDER, False, "episodic",
             "Reorder LAB-0331 at DC-TX: draft with QuickTest Global was rejected by procurement because the "
             "supplier is not FDA registered; reordered from Clarity Diagnostics.",
             {"product_id": "LAB-0331", "dc_id": "DC-TX", "supplier_id": "SUP-CLAR", "outcome": "rejected_then_fixed"},
             50),
        ]
    ]

    docs[C.PROCEDURES] = []
    for agent, category, pattern, rule, weight in [
        (AGENT_RESOLUTION, "carrier", "Cold-chain shipment needs expedite or carrier switch",
         "Only use cold-chain certified carriers (CAR-A or CAR-C) for cold-chain product.", 2.0),
        (AGENT_RESOLUTION, "expedite", "Oncology shipment delayed two days or more",
         "Check inter-DC transfer options before proposing a premium expedite.", 1.0),
        (AGENT_REORDER, "supplier", "Laboratory test kits at DC-TX",
         "Prefer Clarity Diagnostics (SUP-CLAR) for LAB-0331 at DC-TX.", 1.5),
        (AGENT_RETURNS, "disposition", "Temperature excursion on refrigerated product",
         "Never restock excursion returns; return to manufacturer when the manufacturer's shipper caused it, "
         "otherwise destroy via reverse distributor.", 2.0),
        (AGENT_RETURNS, "triage", "Facility with three or more returns in 30 days",
         "Escalate to a returns specialist instead of auto-approving credit.", 1.0),
    ]:
        rid = rule_id_for(agent, rule)
        docs[C.PROCEDURES].append(({"realm_id": r, "rule_id": rid}, _scoped(settings, {
            "rule_id": rid, "agent_id": agent, "category": category, "pattern": pattern, "rule": rule,
            "text": f"{pattern}\n{rule}", "status": "active", "weight": weight, "applied_count": 0,
            "evidence_count": 1, "source": "seed", "created_at": now,
        })))
    return docs


def consumption_documents(settings: Settings, days: int = 30) -> list[dict[str, Any]]:
    """Daily consumption with an upward trend for MED-3017, LAB-0331 and MED-0084 over the last 14 days."""
    now = utcnow().replace(hour=12, minute=0, second=0, microsecond=0)
    rising = {"MED-3017", "LAB-0331", "MED-0084"}
    out = []
    for pid, dc, *_rest, daily_use in INVENTORY:
        for day in range(days, 0, -1):
            wobble = ((day * 7 + len(pid)) % 5 - 2) / 20  # deterministic ±10 %
            trend = 1.25 if pid in rising and day <= 14 else 1.0
            base = daily_use / 1.12 if pid in rising else daily_use
            out.append({
                "ts": now - timedelta(days=day),
                "meta": {"realm_id": settings.realm_id, "product_id": pid, "dc_id": dc},
                "quantity": max(1, round(base * trend * (1 + wobble))),
            })
    return out


OPERATIONAL = (C.INVENTORY, C.PURCHASE_ORDERS, C.SHIPMENTS, C.REORDER_ALERTS, C.RETURNS, C.MEMORIES,
               C.PROCEDURES, C.APPROVALS, C.AGENT_RUNS, C.DEAD_LETTERS, C.LOCKS)


def seed(db: Database, settings: Settings, *, reset: bool = False) -> dict[str, int]:
    counts: dict[str, int] = {}
    if reset:
        for name in OPERATIONAL:
            db[name].delete_many({"realm_id": settings.realm_id})
        db[C.CONSUMPTION].delete_many({"meta.realm_id": settings.realm_id})
        db[C.AGENT_STATE].delete_many({"_id": {"$regex": f":{settings.realm_id}$"}})
        db[C.SUPPLIERS].update_many({"realm_id": settings.realm_id}, {"$unset": {"scorecard": ""}})

    for name, pairs in reference_documents(settings).items():
        for key, doc in pairs:
            db[name].replace_one(key, {**doc, **_existing_scorecard(db, name, key)}, upsert=True)
        counts[name] = len(pairs)
    for key, doc in supplier_scorecards(settings):
        db[C.SUPPLIERS].update_one({**key, "scorecard": {"$exists": False}}, {"$set": doc})

    for name, pairs in operational_documents(settings).items():
        inserted = 0
        for key, doc in pairs:
            result = db[name].update_one(key, {"$setOnInsert": doc}, upsert=True)
            inserted += 1 if result.upserted_id is not None else 0
        counts[name] = inserted

    if db[C.CONSUMPTION].count_documents({"meta.realm_id": settings.realm_id}, limit=1) == 0:
        rows = consumption_documents(settings)
        db[C.CONSUMPTION].insert_many(rows)
        counts[C.CONSUMPTION] = len(rows)
    return counts


def _existing_scorecard(db: Database, name: str, key: dict[str, Any]) -> dict[str, Any]:
    if name != C.SUPPLIERS:
        return {}
    existing = db[C.SUPPLIERS].find_one(key, {"scorecard": 1})
    return {"scorecard": existing["scorecard"]} if existing and "scorecard" in existing else {}
