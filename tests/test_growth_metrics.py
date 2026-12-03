from scripts.growth_metrics import parse_views, public_views


def test_parse_public_counts():
    assert parse_views("1.2K") == 1200
    assert parse_views("42") == 42
    assert parse_views("2,5M") == 2500000
    assert parse_views("") is None
    assert parse_views("unknown") is None


def test_public_views_ignore_other_channels_and_missing_metrics():
    html = """
    <div class="tgme_widget_message" data-post="GVOZDIchKAAA/12">
    <span class="tgme_widget_message_views">1.2K</span></div>
    <div class="tgme_widget_message" data-post="other/13">
    <span class="tgme_widget_message_views">99</span></div>
    <div class="tgme_widget_message" data-post="GVOZDIchKAAA/14"></div>
    """
    assert public_views(html, "GVOZDIchKAAA") == {12: (1200, "1.2K")}
