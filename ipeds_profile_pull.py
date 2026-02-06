#!/usr/bin/env python3
import argparse
import csv
import json
import re
import sys
import time
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BASE = "https://educationdata.urban.org/api/v1"
TIMEOUT = (10, 30)  # (connect, read) seconds
VERBOSE = True
DEBUG = False


def _build_session():
    retry = Retry(
        total=5,
        connect=3,
        read=3,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "HEAD"}),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    s = requests.Session()
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


SESSION = _build_session()


def log(msg):
    if VERBOSE:
        print(msg, file=sys.stderr, flush=True)


def debug(msg):
    if DEBUG:
        print(msg, file=sys.stderr, flush=True)


def api_get(url, params=None, timeout=TIMEOUT):
    log(f"GET {url} params={params or {}}")
    start = time.time()
    r = SESSION.get(url, params=params or {}, timeout=timeout)
    r.raise_for_status()
    log(f"OK {url} {time.time() - start:.2f}s")
    return r.json()


def get_all_metadata(endpoint):
    items = []
    page = 1
    while True:
        data = api_get(f"{BASE}/{endpoint}/", params={"page_id": page})
        if isinstance(data, list):
            batch = data
        else:
            batch = data.get("results") or data.get("data") or []
        if not batch:
            break
        items.extend(batch)
        page += 1
    return items


def max_year(years_available):
    if not years_available:
        return None
    nums = [int(x) for x in re.findall(r"\d{4}", str(years_available))]
    return max(nums) if nums else None


def find_endpoint(endpoints, include_keywords, exclude_keywords=None):
    exclude_keywords = exclude_keywords or []
    candidates = []
    for e in endpoints:
        if str(e.get("section")) != "College_university":
            continue
        if str(e.get("class_name")) != "IPEDS":
            continue
        hay = " ".join(
            [
                str(e.get("endpoint_url", "")),
                str(e.get("topic", "") or ""),
                str(e.get("sub_topic", "") or ""),
            ]
        ).lower()
        if any(k in hay for k in exclude_keywords):
            continue
        score = sum(1 for k in include_keywords if k in hay)
        if score > 0:
            candidates.append((score, e))
    candidates.sort(key=lambda x: (-x[0], x[1].get("endpoint_id", 0)))
    return candidates[0][1] if candidates else None


def find_endpoint_by_url_contains(endpoints, url_substring, prefer_non_templated=True, exclude_patterns=None):
    url_substring = url_substring.lower()
    exclude_patterns = [p.lower() for p in (exclude_patterns or [])]
    matches = []
    for e in endpoints:
        endpoint_url = str(e.get("endpoint_url", "")).lower()
        if url_substring in endpoint_url:
            if any(p in endpoint_url for p in exclude_patterns):
                continue
            matches.append(e)
    if not matches:
        return None
    if prefer_non_templated:
        for e in matches:
            endpoint_url = str(e.get("endpoint_url", ""))
            if "{" not in endpoint_url:
                return e
        for e in matches:
            endpoint_url = str(e.get("endpoint_url", ""))
            if "/total/" in endpoint_url:
                return e
    return matches[0]


def normalize_endpoint_url(endpoint_url):
    replacements = {
        "{level_of_study}": "total",
        "{race}": "total",
        "{sex}": "total",
        "{time}": "total",
        "{sector}": "total",
        "{control}": "total",
        "{age}": "total",
        "{award_level}": "total",
        "{cipcode}": "total",
        "{institution_level}": "total",
    }
    for k, v in replacements.items():
        endpoint_url = endpoint_url.replace(k, v)
    return endpoint_url


def get_varlist(endpoint_id, cache):
    if endpoint_id in cache:
        return cache[endpoint_id]
    data = api_get(f"{BASE}/api-varlist/", params={"endpoint_id": endpoint_id})
    if isinstance(data, list):
        cache[endpoint_id] = data
    else:
        cache[endpoint_id] = data.get("results") or data.get("data") or []
    return cache[endpoint_id]


def match_vars(varlist, include_all):
    matches = []
    for v in varlist:
        label = str(v.get("label", "")).lower()
        if all(k in label for k in include_all):
            matches.append(v)
    return matches


def match_vars_any(varlist, keyword_sets):
    for kws in keyword_sets:
        matches = match_vars(varlist, kws)
        if matches:
            return matches
    return []


def pick_best_match(varlist, keyword_sets):
    matches = match_vars_any(varlist, keyword_sets)
    if not matches:
        return None
    matches.sort(key=lambda v: len(str(v.get("label", ""))))
    return matches[0]


def fetch_endpoint_record(endpoint, year, unitid):
    endpoint_url = endpoint["endpoint_url"].replace("{year}", str(year))
    endpoint_url = normalize_endpoint_url(endpoint_url)
    if endpoint_url.startswith("/api/"):
        url = f"https://educationdata.urban.org{endpoint_url}"
    else:
        url = f"{BASE}{endpoint_url}"
    try:
        data = api_get(url, params={"unitid": unitid})
    except requests.exceptions.HTTPError as e:
        log(f"HTTP error fetching {url}: {e}")
        return None
    if isinstance(data, list):
        rows = data
    else:
        rows = data.get("results") or data.get("data") or []
    if not rows:
        return None
    return rows[0]


def main():
    parser = argparse.ArgumentParser(
        description="Fetch select IPEDS profile values via Urban Institute API."
    )
    parser.add_argument("--unitid", type=int, required=True, help="IPEDS UnitID")
    parser.add_argument(
        "--year", type=int, default=None, help="Optional override year for all endpoints"
    )
    parser.add_argument(
        "--debug", action="store_true", help="Verbose matching diagnostics"
    )
    parser.add_argument(
        "--quiet", action="store_true", help="Suppress progress logs"
    )
    parser.add_argument(
        "--out-dir",
        default=".",
        help="Directory to write output files (default: current directory)",
    )
    parser.add_argument(
        "--out-prefix",
        default=None,
        help="Output filename prefix (default: ipeds_<unitid>)",
    )
    args = parser.parse_args()

    global VERBOSE, DEBUG
    VERBOSE = not args.quiet
    DEBUG = args.debug

    endpoints = get_all_metadata("api-endpoints")

    ep_adm = find_endpoint_by_url_contains(endpoints, "/admissions-enrollment/")
    ep_sfa = find_endpoint_by_url_contains(endpoints, "/student-financial-aid/")
    ep_enr12 = find_endpoint_by_url_contains(endpoints, "/12-month-enrollment/")
    # Exclude /race/ and /age/ endpoints - they currently return 500 errors
    ep_enr = find_endpoint_by_url_contains(endpoints, "/fall-enrollment/", exclude_patterns=["/race/", "/age/"])
    ep_fin = find_endpoint_by_url_contains(endpoints, "/finance/")
    ep_hr = find_endpoint_by_url_contains(endpoints, "/employees/")

    if not ep_hr:
        ep_hr = find_endpoint_by_url_contains(endpoints, "/human-resources/")

    out = {"unitid": args.unitid, "sections": {}}
    varlist_cache = {}

    if ep_adm:
        year = args.year or max_year(ep_adm.get("years_available"))
        varlist = get_varlist(ep_adm["endpoint_id"], varlist_cache)
        vars_needed = {
            "number_applied": [
                ["number", "applied"],
                ["applicants", "total"],
                ["applied", "total"],
            ],
            "number_admitted": [
                ["number", "admitted"],
                ["admissions", "total"],
                ["admitted", "total"],
            ],
            "number_enrolled": [
                ["number", "enrolled"],
                ["enrolled", "total"],
                ["enrollment", "total"],
            ],
        }
        record = fetch_endpoint_record(ep_adm, year, args.unitid)
        section = {"year": year, "endpoint": ep_adm["endpoint_url"], "values": {}}
        if record:
            for key, kws in vars_needed.items():
                var = pick_best_match(varlist, kws)
                if var:
                    section["values"][key] = {
                        "variable": var["variable"],
                        "label": var["label"],
                        "value": record.get(var["variable"]),
                    }
                else:
                    section["values"][key] = {"variable": None, "label": None, "value": None}
                    if DEBUG:
                        candidates = match_vars_any(varlist, [[k] for k in kws[0]])
                        debug(f"Admissions candidates for {key}: {[c.get('label') for c in candidates[:10]]}")
        out["sections"]["admissions"] = section

    if ep_sfa:
        year = args.year or max_year(ep_sfa.get("years_available"))
        varlist = get_varlist(ep_sfa["endpoint_id"], varlist_cache)
        record = fetch_endpoint_record(ep_sfa, year, args.unitid)
        section = {"year": year, "endpoint": ep_sfa["endpoint_url"], "values": {}}
        if record:
            sfa_targets = {
                "any_grant": [
                    ["degree/certificate-seeking", "undergraduate", "grant"],
                    ["degree/certificate-seeking", "undergraduate", "any grant"],
                ],
                "pell_grant": [
                    ["degree/certificate-seeking", "undergraduate", "pell"],
                    ["pell grant", "undergraduate"],
                ],
                "federal_loan": [
                    ["degree/certificate-seeking", "undergraduate", "loan"],
                    ["federal loan", "undergraduate"],
                ],
            }
            for key, kws in sfa_targets.items():
                matches = match_vars_any(varlist, kws)
                if matches:
                    section["values"][key] = []
                    for v in matches:
                        section["values"][key].append(
                            {
                                "variable": v["variable"],
                                "label": v["label"],
                                "value": record.get(v["variable"]),
                            }
                        )
        out["sections"]["student_financial_aid"] = section

    if ep_enr12:
        year = args.year or max_year(ep_enr12.get("years_available"))
        varlist = get_varlist(ep_enr12["endpoint_id"], varlist_cache)
        record = fetch_endpoint_record(ep_enr12, year, args.unitid)
        section = {"year": year, "endpoint": ep_enr12["endpoint_url"], "values": {}}
        if record:
            v = pick_best_match(
                varlist,
                [
                    ["12-month", "unduplicated", "headcount", "total"],
                    ["unduplicated", "headcount", "total"],
                ],
            )
            if v:
                section["values"]["total_12_month_unduplicated_headcount"] = {
                    "variable": v["variable"],
                    "label": v["label"],
                    "value": record.get(v["variable"]),
                }
        out["sections"]["enrollment_12_month"] = section

    if ep_enr:
        year = args.year or max_year(ep_enr.get("years_available"))
        varlist = get_varlist(ep_enr["endpoint_id"], varlist_cache)
        record = fetch_endpoint_record(ep_enr, year, args.unitid)
        section = {"year": year, "endpoint": ep_enr["endpoint_url"], "values": {}}
        if record:
            # Try standard enrollment variable first
            v = pick_best_match(
                varlist,
                [
                    ["total", "enrollment"],
                    ["total", "fall enrollment"],
                    ["enrollment", "fall"],
                ],
            )
            if v:
                section["values"]["total_enrollment"] = {
                    "variable": v["variable"],
                    "label": v["label"],
                    "value": record.get(v["variable"]),
                }
            # Fallback for /residence/ endpoint - use enrollment_fall directly
            elif "enrollment_fall" in record:
                section["values"]["total_enrollment"] = {
                    "variable": "enrollment_fall",
                    "label": "Fall enrollment (from residence data)",
                    "value": record.get("enrollment_fall"),
                }
        out["sections"]["enrollment_total"] = section

    if ep_fin:
        year = args.year or max_year(ep_fin.get("years_available"))
        varlist = get_varlist(ep_fin["endpoint_id"], varlist_cache)
        record = fetch_endpoint_record(ep_fin, year, args.unitid)
        section = {"year": year, "endpoint": ep_fin["endpoint_url"], "values": {}}
        if record:
            v = pick_best_match(
                varlist,
                [
                    ["core", "revenues", "fte"],
                    ["core", "revenues", "per", "fte"],
                ],
            )
            if v:
                section["values"]["core_revenues_per_fte"] = {
                    "variable": v["variable"],
                    "label": v["label"],
                    "value": record.get(v["variable"]),
                }
        out["sections"]["finance"] = section

    if ep_hr:
        year = args.year or max_year(ep_hr.get("years_available"))
        varlist = get_varlist(ep_hr["endpoint_id"], varlist_cache)
        record = fetch_endpoint_record(ep_hr, year, args.unitid)
        section = {"year": year, "endpoint": ep_hr["endpoint_url"], "values": {}}
        if record:
            v = pick_best_match(
                varlist,
                [
                    ["total", "all", "staff"],
                    ["total", "staff"],
                    ["total", "employees"],
                ],
            )
            if v:
                section["values"]["total_all_staff"] = {
                    "variable": v["variable"],
                    "label": v["label"],
                    "value": record.get(v["variable"]),
                }
        out["sections"]["human_resources"] = section

    print(out)

    out_dir = Path(args.out_dir).expanduser().resolve()
    out_prefix = args.out_prefix or f"ipeds_{args.unitid}"
    json_path = out_dir / f"{out_prefix}.json"
    csv_path = out_dir / f"{out_prefix}.csv"

    json_path.parent.mkdir(parents=True, exist_ok=True)

    with json_path.open("w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, sort_keys=False)

    rows = []
    for section_name, section in out.get("sections", {}).items():
        values = section.get("values", {})
        for key, payload in values.items():
            if isinstance(payload, list):
                for item in payload:
                    rows.append(
                        {
                            "unitid": out["unitid"],
                            "section": section_name,
                            "metric": key,
                            "variable": item.get("variable"),
                            "label": item.get("label"),
                            "value": item.get("value"),
                            "year": section.get("year"),
                            "endpoint": section.get("endpoint"),
                        }
                    )
            else:
                rows.append(
                    {
                        "unitid": out["unitid"],
                        "section": section_name,
                        "metric": key,
                        "variable": payload.get("variable"),
                        "label": payload.get("label"),
                        "value": payload.get("value"),
                        "year": section.get("year"),
                        "endpoint": section.get("endpoint"),
                    }
                )

    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "unitid",
                "section",
                "metric",
                "variable",
                "label",
                "value",
                "year",
                "endpoint",
            ],
        )
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
