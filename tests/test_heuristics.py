"""Offline tests for the rule-based parts (no browser, no network)."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import dealer_lead as d


def f(**kw):
    base = dict(tag="input", type="text", name="", id="", ph="", ac="", aria="", label="", required=False)
    base.update(kw)
    return base


def test_classify_fields():
    assert d.classify(f(name="FirstName")) == "first"
    assert d.classify(f(label="Last Name*")) == "last"
    assert d.classify(f(type="email")) == "email"
    assert d.classify(f(type="tel", name="contact_phone")) == "phone"
    assert d.classify(f(ph="ZIP Code")) == "zip"
    assert d.classify(f(tag="textarea", name="comments")) == "message"
    assert d.classify(f(label="Your Name")) == "fullname"
    assert d.classify(f(type="submit")) is None


def test_inventory_link_scoring():
    base = "https://www.exampledealer.com/"
    good = d.score_inventory_link({"href": base + "new-inventory/index.htm", "text": "New Inventory"}, base)
    used = d.score_inventory_link({"href": base + "used-inventory/index.htm", "text": "Used Inventory"}, base)
    model = d.score_inventory_link({"href": base + "new-inventory/index.htm?model=Camry", "text": "Camry"}, base)
    offsite = d.score_inventory_link({"href": "https://other.com/new-inventory/", "text": "New Inventory"}, base)
    assert good >= 8 and good > model and used < 0 and offsite < 0


def test_success_and_error_text():
    assert d.SUCCESS_RE.search("We have received your information and a representative will contact you shortly.")
    assert d.SUCCESS_RE.search("Thank you! Your request has been submitted.")
    assert not d.SUCCESS_RE.search("Get Today's Price")
    assert d.ERROR_RE.search("Email is required")


def test_vin_and_same_site():
    assert d.VIN_RE.search("/new-Mesa-2027-Toyota-Corolla-5YFB4MDE4VP540121")
    assert d.same_site("https://shop.dealer.com/x", "https://www.dealer.com/")
    assert not d.same_site("https://express.dealer.com/x", "https://www.dealer.com/")
