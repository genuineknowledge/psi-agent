"""policy_query: structured 2026 national-subsidy policy parameters.

Returns the current 2026 parameters with the source, document number and dates, a label stating which year's
rules apply, a 2025 comparison, and validity dates.

- All parameters come from the fact card ``fact-cards/guobu-2026.yaml`` (``_fact_cards.load_card``), shared with
  ``subsidy_calc``. This file holds no rate, cap, threshold or category literals.
- Category matching uses the shared ``_guobu_categories`` (allowlist + suffix match), so `电视柜` / `空调扇`
  are not misread as `电视` / `空调`.
- Results carry ``fact_card_version`` / ``verified_at`` / ``expires_at``. The model decides whether the card
  is expired; past ``expires_at`` it must search the latest official sources.
- Only national rules are covered; for a given province the result says local rules are unknown.
- Deterministic: no network, no live search. Answers must state that the policy follows official documents
  and the settlement page.
"""

import json

from _fact_cards import category_names, load_card, params_of, supported_text
from _guobu_categories import match_category

# Fact card name (``<agent>/fact-cards/<name>.yaml``). Edit that card to change policy, not this file.
_CARD = "guobu-2026"


async def policy_query(subject: str = "", region: str = "", return_json: bool = True) -> str:
    """Query 2026 policy parameters (year label, 2025 comparison, validity). subject=category, region=province.

    Only national rules are covered. With region set, `policy.地方细则` says that province's rules are not
    covered and unknown; no local numbers are given.

    中文关键词: 政策, 补贴政策, 政策参数, 2026政策, 以旧换新政策
    """
    card = await load_card(_CARD)
    notes = card["notes"]
    labels = card["labels"]
    supported = supported_text(card)
    key = match_category(subject, category_names(card))
    if not key:
        return json.dumps(
            {
                "ok": False,
                "reason": str(notes["unknown_category_tpl"]).format(category=subject, supported=supported),
                "quota_label": labels["current"],
                "suggest_search": True,
                "hint": notes["policy_hint"],
                "fact_card_version": card["version"],
                "verified_at": card["verified_at"],
                "expires_at": card["expires_at"],
            },
            ensure_ascii=False,
        )

    pol = params_of(card, key)
    result = {
        "ok": True,
        "query": {"subject": subject, "region": region or notes["region_none"]},
        "policy": {
            "年份": card["year"],
            "口径标签": labels["policy"],
            "品类": pol["category_label"],
            "补贴比例": pol["rate_label"],
            "单件上限": pol["cap_label"],
            "能效要求": pol["energy_label"],
            "价格门槛": pol["gate_label"],
            "件数": pol["quota_label"],
            "来源": pol["source"],
            "印发/实施": card["issued"],
            "2025旧口径": card["previous_year"],
            "适用范围": "全国",
            "地方细则": str(notes["local_policy_tpl"]).format(region=region) if region else notes["local_policy_none"],
        },
        "fact_card_version": card["version"],
        "verified_at": card["verified_at"],
        "expires_at": card["expires_at"],
        "note": str(notes["policy_note"]).format(expires_at=card["expires_at"]),
    }
    return json.dumps(result, ensure_ascii=False) if return_json else str(result)
