def validate_citations(
    result: dict,
    evidence_list: list[dict],
) -> dict:

    evidence_map = {
        item["evidence_id"]: item
        for item in evidence_list
    }

    valid_claims = []
    invalid_claims = []

    for claim_item in result.get("claims", []):

        claim = claim_item.get("claim", "").strip()

        evidence_ids = claim_item.get(
            "evidence_ids",
            [],
        )

        quotes = claim_item.get(
            "quotes",
            [],
        )

        # Claim 必须有内容和引用
        if not claim or not evidence_ids or not quotes:
            invalid_claims.append({
                "claim": claim,
                "reason": "结论内容或引用信息缺失",
            })
            continue

        # 引用 ID 必须存在
        if any(
            evidence_id not in evidence_map
            for evidence_id in evidence_ids
        ):
            invalid_claims.append({
                "claim": claim,
                "reason": "引用了不存在的 Evidence ID",
            })
            continue

        # 引用的原文必须真实存在于证据块中
        quote_valid = True

        for quote_item in quotes:

            evidence_id = quote_item.get(
                "evidence_id",
                "",
            )

            quote = quote_item.get(
                "quote",
                "",
            ).strip()

            if evidence_id not in evidence_ids:
                quote_valid = False
                break

            if evidence_id not in evidence_map:
                quote_valid = False
                break

            source_text = evidence_map[
                evidence_id
            ]["content"]

            if not quote or quote not in source_text:
                quote_valid = False
                break

        if not quote_valid:
            invalid_claims.append({
                "claim": claim,
                "reason": "引用原文不存在于对应证据块",
            })
            continue

        # 引用 ID 与 quote 的证据 ID 必须一致
        quote_ids = {
            item.get("evidence_id")
            for item in quotes
        }

        if not quote_ids.issubset(set(evidence_ids)):
            invalid_claims.append({
                "claim": claim,
                "reason": "Quote 与 Claim 的 Evidence ID 不匹配",
            })
            continue

        valid_claims.append(claim_item)

    # 不能让模型自己说 answerable 就视为有证据
    answerable = bool(valid_claims)

    return {
        "answerable": answerable,
        "claims": valid_claims,
        "invalid_claims": invalid_claims,
        "insufficient_reason": (
            result.get("insufficient_reason", "")
            if not answerable
            else ""
        ),
    }