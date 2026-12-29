"""Parse CLI-reported facts, never estimate account costs or model identity."""
from hub.options import COUNTERS, CREDIT_STATUSES, numeric, usage

def reported_usage(event):
    if not isinstance(event,dict):return {}
    meta=event.get("_meta")
    meta=meta if isinstance(meta,dict) else {}
    snap=meta.get("codebuddy.ai/turnUsage")
    total=snap.get("total") if isinstance(snap,dict) and snap.get("kind")=="snapshot" else None
    models=[]
    if isinstance(total,dict):
        # This is the same terminal snapshot already emitted by usage_update.
        # Never add snapshot totals to cumulative session usage or old sessionCost.
        data=total.get("usage")
        out={k:data[k] for k in COUNTERS if k!="credits" and isinstance(data,dict) and k in data}
        state=total.get("creditStatus")
        out["credit_status"]=state if state in CREDIT_STATUSES else "unknown"
        if out["credit_status"] in ("known","partial") and numeric(total.get("credits")):
            out["credits"]=total["credits"]
        stages=snap.get("stages")
        if isinstance(stages,list):
            models.extend(s.get("model") for s in stages if isinstance(s,dict) and s.get("source")=="model")
    else:
        data=event.get("usage")
        out={k:data[k] for k in COUNTERS if k!="credits" and isinstance(data,dict) and k in data}
        cost=meta.get("codebuddy.ai/sessionCost")
        if isinstance(cost,dict):
            for k in ("totalCredits","total_credits","credits"):
                if numeric(cost.get(k)):
                    out["credits"]=cost[k]
                    break
        # Legacy result-level fields may be absent; never use requested ID.
        # Prefer turn-local stages when the terminal snapshot exists, since
        # session-level modelUsage may include previous turns.
        models.append(event.get("model"))
        model_usage=event.get("modelUsage")
        if isinstance(model_usage,dict):models.extend(k for k,v in model_usage.items() if isinstance(v,dict))
    out["actual_models"]=models
    return usage(out)

def aggregate_usage(rows):
    totals={}; known=0; count=0; actual_model_tasks=0
    credit_status_counts=dict.fromkeys(CREDIT_STATUSES,0)
    counter_reported_tasks=dict.fromkeys(COUNTERS,0)
    models={}
    for row in rows:
        count+=1
        u=usage(row)
        credit_status_counts[u.get("credit_status","unknown")]+=1
        if any(k in u for k in COUNTERS):known+=1
        for k in COUNTERS:
            if k in u:
                totals[k]=totals.get(k,0)+u[k]
                counter_reported_tasks[k]+=1
        if u.get("actual_models"):
            actual_model_tasks+=1
            for model in u["actual_models"]:models[model]=models.get(model,0)+1
    return {"tasks":count,"reported_tasks":known,"totals":totals,"balance":None,
            "credit_status_counts":credit_status_counts,"counter_reported_tasks":counter_reported_tasks,
            "actual_model_tasks":actual_model_tasks,"actual_model_task_counts":models}

