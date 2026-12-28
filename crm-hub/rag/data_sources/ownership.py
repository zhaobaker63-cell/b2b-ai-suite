"""Field-level policy shared by CRM synchronization and manual maintenance."""
import copy
from datetime import datetime, timezone
from knowledge_document import field_diff

CRM_FIELDS = frozenset({"Product_Name", "Source_Basics", "Specifications", "Main_Image", "Source_Status", "Factory_Offers"})
MANUAL_FIELDS = frozenset({"Knowledge_Entries", "Manual_Selling_Points", "Extended_Knowledge"})
RAG_FIELDS = frozenset({"ProductID", "Product_Category", "Function_Tags", "Scenario_Tags",
                        "Special_Features", "Knowledge_Only", "Lifecycle"})


def metadata(field, owner, source, verification):
    return {"field_name": field, "owner": owner, "source": source,
            "update_policy": "source_three_way" if owner == "crm" else "explicit_manual" if owner == "manual" else "derived_or_reviewed",
            "verification_status": verification, "last_updated_at": datetime.now(timezone.utc).isoformat()}


def merge_source(old, incoming, baseline, source_id):
    result = copy.deepcopy(old)
    policies = result.setdefault("Field_Ownership", {})
    conflicts = []
    for field in sorted(CRM_FIELDS):
        if field not in incoming or incoming[field] is None:
            continue  # Missing and null never erase local knowledge.
        value = incoming[field]
        policy = policies.get(field)
        if field in result and (policy is None or policy.get("owner") != "crm"):
            if result[field] != value:
                conflicts.append({"field": field, "reason": "OWNER_NOT_CRM"})
            continue
        previous = baseline.get(field, [] if field == "Factory_Offers" else None)
        if field in result and previous != result[field] and result[field] != value:
            if value != previous:
                conflicts.append({"field": field, "reason": "BOTH_CHANGED"})
            continue
        if policy and policy.get("locked"):
            if result.get(field) != value:
                conflicts.append({"field": field, "reason": "MANUAL_LOCK"})
            continue
        if result.get(field) != value:
            result[field] = copy.deepcopy(value)
            verification = "source_raw" if field in {"Source_Basics", "Specifications", "Source_Status"} else "source_verified"
            policies[field] = metadata(field, "crm", source_id, verification)
    return result, conflicts, field_diff(old, result)



def complete_ownership(document):
    policies = document.setdefault("Field_Ownership", {})
    for field in list(document) + ["$markdown"]:
        if field == "Field_Ownership" or field in policies:
            continue
        owner = "rag" if field in RAG_FIELDS or field in {"CRM_Source", "Knowledge_Updated_At"} else "manual"
        policies[field] = metadata(field, owner, "rag" if owner == "rag" else "legacy_or_manual", "preserved")
    return document

def manual_guard(old, merged):
    policies = old.get("Field_Ownership") or {}
    for field, policy in policies.items():
        if policy.get("owner") != "manual" and old.get(field) != merged.get(field):
            raise ValueError("Field is not owned by manual maintenance: " + field)
    for field in ("ProductID", "CRM_Source"):
        if field in old and old.get(field) != merged.get(field):
            raise ValueError("Stable identity cannot be edited by a maintenance import")
