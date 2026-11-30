"""National-subsidy category normalization. The alias table is not here: it lives in ``sources/category-enum.yaml``.

This module only normalizes among the categories registered on the fact card
(``fact-cards/guobu-2026.yaml``, passed in as the candidate set). Tier membership comes from the card's
``tier`` via ``_fact_cards.params_of()``.
"""

from collections.abc import Iterable

import _category_enum


def match_category(subject: str, categories: Iterable[str]) -> str | None:
    """Return the normalized category name, or ``None`` when it cannot be determined.

    *categories* is the set registered on the fact card (``_fact_cards.category_names()``) and is also the
    candidate set: the result is always in it, otherwise ``None``. Aliases come from
    ``sources/category-enum.yaml``; the rule is exact match or alias suffix, longest match wins, so
    `平板电脑` resolves to `平板` rather than `电脑` when both are candidates.

    No semantic guessing: compounds such as `电视柜` / `空调扇` / `手机壳` do not end in a category word and
    never match; the layer above stops them when the model cannot map them to the enum.

    Raises ``FileNotFoundError`` if the table is missing, rather than falling back silently to "no category
    is known", which would wrongly tell users the category is outside the subsidy.
    """
    return _category_enum.match_among(_category_enum.load_enum_sync(), subject, categories)
