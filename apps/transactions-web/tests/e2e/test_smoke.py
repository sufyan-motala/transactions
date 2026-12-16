from playwright.sync_api import Page, expect


def test_register_lands_signed_in(page: Page, live_server, register) -> None:
    register()
    expect(page.get_by_role("link", name="Settings").or_(page.get_by_text("Settings")).first).to_be_visible()


def test_demo_visitor_sees_sample_data(page: Page, demo_server) -> None:
    page.goto(demo_server.url)
    expect(page.get_by_text("Demo with sample data")).to_be_visible()
