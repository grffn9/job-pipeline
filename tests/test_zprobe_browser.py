import pytest
from test_ui import browser, interview_card, interviews_page, site  # noqa: F401

CARET = """() => { const e = document.activeElement;
  return [e.tagName, e.className, e.name, e.selectionStart, e.value, scrollY]; }"""


@pytest.mark.parametrize("home", ["Home", "Meta+ArrowLeft"])
def test_probe(site, browser, home):  # noqa: F811
    page, first, second, _ = interviews_page(site, browser)
    held = []
    page.route("**/api/interviews/prep", lambda route: held.append(route))
    page.click(f"{interview_card(first)} .prep-generate")
    out = []
    for form in (f"{interview_card(second)} form.new-upcoming", f"{interview_card(first)} form.log-prior"):
        page.locator(form).locator("xpath=ancestor::details/summary").click()
        page.click(f"{form} textarea")
        page.keyboard.type("Went well")
        out.append(("typed", page.evaluate(CARET)))
        page.keyboard.press(home)
        out.append((home, page.evaluate(CARET)))
        page.keyboard.press("ArrowRight")
        out.append(("right", page.evaluate(CARET)))
        page.wait_for_timeout(300)
        out.append(("later", page.evaluate(CARET)))
    prep = {"questions": [{"question": "Why us?"}], "advice": [], "generated_at": "2026-12-01"}
    held[0].fulfill(json={"prep": prep})
    page.wait_for_selector(f"{interview_card(first)} .prep-question")
    out.append(("redrawn", page.evaluate(CARET)))
    page.keyboard.type("+")
    out.append(("plus", page.evaluate(CARET)))
    for line in out:
        print("CARET", home, line)
