"""English amounts and dates support the same figures written in Chinese. Synthetic."""

from decimal import Decimal

from project_watch.studio.public_profile import _figures, _supported_text


def test_english_amounts_normalise_like_chinese_ones():
    assert (Decimal('700.0'), '万美元', 'USD', False) in set(_figures('Raised $7M Seed Funding'))
    assert (Decimal('5200.0'), '万美元', 'USD', False) in set(_figures('MindRank raised US$52 million'))
    assert (Decimal('120000.00'), '万美元', 'USD', False) in set(_figures('a $1.2 billion deal'))
    assert list(_figures('model v2.5M parameters')) == []  # no currency, no amount


def test_english_and_timeline_dates_carry_year_and_month():
    for text in ('May 2021', 'March 15, 2023', '2021 May', '2021.05'):
        figures = set(_figures(text))
        assert (Decimal(text[:4] if text[0] == '2' else text[-4:]), '年', '', False) in figures


def test_a_chinese_fact_is_supported_by_an_english_source():
    source = 'Hangzhou\n2021 May\nRaised $7M Seed Funding from Sherpa Healthcare Partners\n2023 Jul\nSecured $23M'
    assert _supported_text('2021年5月完成700万美元种子轮融资', [source]) == ('2021年5月完成700万美元种子轮融资', 0)
    assert _supported_text('2023年7月完成2300万美元A+轮融资', [source])[1] == 0
    # A different amount or month is still unsupported.
    assert _supported_text('完成800万美元种子轮融资', [source]) == ('', 1)
    assert _supported_text('2021年6月完成种子轮融资', [source]) == ('', 1)


def test_a_provenance_date_matching_the_source_publication_is_not_a_claim():
    quote = ['据公司披露，目前已取得5项IND批件，此外拥有8款PCC']
    text = '据公司披露（2026-11-30报道），目前已取得5项IND批件，拥有8款PCC'
    assert _supported_text(text, quote, published=['2026-11-30']) == (text, 0)
    assert _supported_text('2024年10月报道中，张龙为联合创始人', ['联合创始人张龙'], published=['2024-10-12'])[1] == 0
    # Another month than the publication is an unsupported date.
    assert _supported_text('2024年9月报道中，张龙为联合创始人', ['联合创始人张龙'], published=['2024-10-12']) == ('', 1)
