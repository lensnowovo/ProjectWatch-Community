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


def test_a_dollar_amount_in_a_chinese_fact_is_checked():
    assert _supported_text('公司完成$50M B轮融资', ['unrelated text 123']) == ('', 1)
    assert _supported_text('融资€80M', ['raised €80M'])[1] == 0
    assert _supported_text('融资€80M', ['raised €90M']) == ('', 1)
    # An amount the normaliser cannot place must appear literally.
    assert _supported_text('完成$5MM融资', ['other']) == ('', 1)
    assert _supported_text('完成$5MM融资', ['raised $5MM'])[1] == 0
    assert _supported_text('完成5200万美元B轮', ['raised US$52M'])[1] == 0


def test_month_and_day_values_are_exact():
    assert {(Decimal('5'), '月'), (Decimal('2021'), '年')} <= {(v, u) for v, u, *_ in _figures('2021 May')}
    assert (Decimal('15'), '日', '', False) in set(_figures('15 March 2023'))
    assert (Decimal('3'), '月', '', False) in set(_figures('March 15, 2023'))
    assert (Decimal('32'), '日', '', False) not in set(_figures('March 32, 2023'))


def test_decimals_versions_verbs_and_line_breaks_are_not_dates():
    assert _supported_text('2023年6月完成融资', ['revenue of RMB 2023.6 million']) == ('', 1)
    assert _supported_text('2021年5月发布', ['version 2021.05']) == ('', 1)
    assert _supported_text('2021年5月成立', ['Revenue in 2021 may be restated']) == ('', 1)
    assert _supported_text('2021年3月成立', ['Founded in 2021\nMarch 2022: Series A']) == ('', 1)


def test_an_english_negation_is_not_support():
    assert _supported_text('融资500万美元', ['the company did not raise $5M']) == ('', 1)


def test_a_company_announcement_date_is_still_a_claim():
    from project_watch.studio.public_profile import _supported_occurrence_date

    # The source published in December reports an older event; "12月公告启动" is not provenance.
    assert _supported_text('2025年12月公告启动III期临床', ['公司已于2024年3月启动III期临床'],
                           published=['2025-12-03']) == ('', 1)
    assert _supported_text('2025年12月报道中，公司启动III期', ['公司启动III期'], published=['2025-12-03'])[1] == 0
    assert _supported_occurrence_date('2025-12', ['公司于2025年12月公告完成融资']) == '2025-12'
