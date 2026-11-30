"""Exercise the built UI across tabs, using per-team API responses."""

import os


def test_workspace_tabs_and_removed_membership(page):
    from playwright.sync_api import expect

    teams = [
        {
            "id": "alpha",
            "name": "Alpha",
            "organization": "ACME",
            "org_id": "corp",
            "role": "editor",
        },
        {
            "id": "beta",
            "name": "Beta",
            "organization": "ACME",
            "org_id": "corp",
            "role": "viewer",
        },
    ]
    page.context.route(
        "**/api/workspace",
        lambda route: route.fulfill(json={"authenticated": True, "teams": teams}),
    )

    def docs(route):
        team = route.request.headers.get("x-tenant-id")
        route.fulfill(
            json=[
                {
                    "id": team,
                    "version": "v1",
                    "filename": team + ".txt",
                    "status": "uploaded",
                }
            ]
        )

    page.context.route("**/api/documents", docs)
    origin = os.getenv("E2E_BASE_URL", "http://localhost:4321")
    page.goto(origin + "/?team=alpha")
    expect(page.locator("#workspace-select")).to_have_value("alpha")
    second = page.context.new_page()
    second.goto(origin + "/?team=beta")
    expect(second.locator("#workspace-select")).to_have_value("beta")
    for tab, team in ((page, "alpha"), (second, "beta")):
        with tab.expect_response(
            lambda r, team=team: (
                r.url.endswith("/api/documents")
                and r.request.headers.get("x-tenant-id") == team
            )
        ):
            tab.locator("button[data-screen=docs]").click()
    second.locator("#workspace-select").select_option("alpha")
    expect(second).to_have_url(origin + "/?team=alpha")
    page.locator("#workspace-select").select_option("beta")
    expect(page).to_have_url(origin + "/?team=beta")
    teams.pop()
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page).to_have_url(origin + "/?team=alpha")
    expect(second.locator("#workspace-select")).to_have_value("alpha")
    second.close()
