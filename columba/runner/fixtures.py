"""The fixture step (story 7.4a D6): an Odoo shell script, fed on stdin to
`odoo-bin shell` by `odoo-env fixtures` and after every install on
`scratch`.

It makes what a review needs on a database installed from nothing, with
invented values only: the five languages, a Poland company with a chart of
accounts, a MyCompassion website per company with the 2025 theme, PayU (GPO)
on the Poland company with BLIK in test mode and obviously fake
credentials, a fund with suggested amounts in each company, and an
available child with an active web hold. Then what the modules' own tests
look up in a database (story 8.4): active currencies, titles on the public
forms, no default sales tax, and a child no longer available.

Idempotent: each step finds its record before it makes one. Each step runs
in a savepoint (the company's creation commits instead: creating a company
releases the savepoint), so one failure does not stop the others. A step
whose module the stack lacks is `skipped`. One line per step:

    FIXTURE <step> ok|failed|skipped <seconds> [detail]

`odoo-env` parses these lines into db-history.jsonl's `fixtures`. Odoo's
shell runs this file with `env` and `__name__ == "__main__"`; imported as a
module (tests, `odoo-env`), it runs nothing. It must not import columba:
Odoo's Python does not have it.
"""

import time
import traceback
from datetime import datetime, timedelta

LANGUAGES = ["en_US", "de_DE", "fr_CH", "it_IT", "pl_PL"]
STEPS = (
    "languages",
    "pl_company",
    "currencies",
    "websites",
    "titles",
    "payu_provider",
    "sale_taxes",
    "funds",
    "child",
    "departed_child",
)
PL_COMPANY_NAME = "Compassion Polska (fixture)"
FUND_NAME = "Fixture fund"
CHILD_NAME = "Ana Fixture"
# What a review may quote although a copy could hold it (story 8.3).
INVENTED_NAMES = (PL_COMPANY_NAME, FUND_NAME, CHILD_NAME)
CHILD_GLOBAL_ID = "FIXTURE00001"
DEPARTED_GLOBAL_ID = "FIXTURE00002"
HOLD_DAYS = 60
# The titles partner_salutation's own migration publishes; an install from
# nothing publishes none.
PUBLIC_TITLES = ("base.res_partner_title_mister", "base.res_partner_title_madam")
THEME = "theme_compassion_2025"
# Obviously fake values, never real credentials; the isolation that follows
# puts PayU's public sandbox values or dummies in their place.
FAKE_PAYU = {
    "payu_gpo_pos_id": "000000",
    "payu_gpo_client_id": "000000",
    "payu_gpo_client_secret": "fixture-not-a-secret",
    "payu_gpo_second_key": "fixture-not-a-secret",
}


class Skip(Exception):
    """The step's module is not installed."""


def line(name, result, seconds, detail=""):
    text = f"FIXTURE {name} {result} {seconds:.1f}"
    return f"{text} {detail}".rstrip()


class Fixtures:
    def __init__(self, env, out=print):
        self.env = env
        self.out = out
        self.results = {}

    # --- helpers ---------------------------------------------------------

    def has(self, model, *fields):
        if model not in self.env:
            return False
        names = self.env[model]._fields
        return all(f in names for f in fields)

    def need(self, model, *fields):
        if not self.has(model, *fields):
            raise Skip(f"{model} {' '.join(fields)}".strip())

    def installed(self, module):
        found = (
            self.env["ir.module.module"]
            .sudo()
            .search([("name", "=", module), ("state", "=", "installed")], limit=1)
        )
        return bool(found)

    def main_company(self):
        return self.env.ref("base.main_company")

    def pl_company(self):
        main = self.main_company()
        companies = self.env["res.company"].sudo().search([])
        found = companies.filtered(
            lambda c: c.partner_id.country_id.code == "PL" and c != main
        )
        return found[:1]

    def step(self, name, fn, savepoint=True):
        started = time.monotonic()
        try:
            if savepoint:
                with self.env.cr.savepoint():
                    detail = fn()
            else:
                detail = fn()
                self.env.cr.commit()
            result = "ok"
        except Skip as skip:
            result, detail = "skipped", f"missing {skip}"
        except Exception as error:  # noqa: BLE001 - reported, the others go on
            if not savepoint:
                self.env.cr.rollback()
            last = traceback.format_exc().strip().splitlines()[-1]
            result, detail = "failed", f"{type(error).__name__}: {last}"[:300]
        self.results[name] = result
        self.out(line(name, result, time.monotonic() - started, detail or ""))
        return result

    # --- the steps ---------------------------------------------------------

    def languages(self):
        langs = self.env["res.lang"].with_context(active_test=False)
        found = langs.search([("code", "in", LANGUAGES)])
        if found.filtered(lambda lang: not lang.active):
            self.env["base.language.install"].create(
                {"lang_ids": [(6, 0, found.ids)], "overwrite": False}
            ).lang_install()
        active = self.env["res.lang"].search([("code", "in", LANGUAGES)])
        return "active " + ",".join(sorted(active.mapped("code")))

    def make_pl_company(self):
        company = self.pl_company()
        if not company:
            pln = self.env.ref("base.PLN")
            pln.active = True
            company = self.env["res.company"].create(
                {
                    "name": PL_COMPANY_NAME,
                    "country_id": self.env.ref("base.pl").id,
                    "currency_id": pln.id,
                    "email": "pl-fixture@example.org",
                    "city": "Warszawa",
                }
            )
        admin = self.env.ref("base.user_admin")
        admin.write({"company_ids": [(4, company.id)]})
        chart = "no accounting"
        if self.has("account.journal") and self.has("account.chart.template"):
            journals = self.env["account.journal"].search_count(
                [("company_id", "=", company.id)]
            )
            if not journals:
                self.env["account.chart.template"].try_loading(
                    "generic_coa", company, install_demo=False
                )
            chart = "chart ok"
        return f"company {company.id}, {chart}"

    def currencies(self):
        # Odoo activates a company's currency, not a pricelist's: the demo
        # EUR pricelist of European partners invoices in an inactive one.
        wanted = self.env.ref("base.EUR")
        wanted |= self.env["res.company"].sudo().search([]).currency_id
        if self.has("product.pricelist", "currency_id"):
            wanted |= self.env["product.pricelist"].sudo().search([]).currency_id
        wanted.filtered(lambda currency: not currency.active).active = True
        return "active " + ",".join(sorted(wanted.mapped("name")))

    def titles(self):
        self.need("res.partner.title", "is_shown_on_public_forms")
        titles = self.env["res.partner.title"]
        if not titles.search_count([("is_shown_on_public_forms", "=", True)]):
            for xmlid in PUBLIC_TITLES:
                titles |= self.env.ref(xmlid)
            titles.is_shown_on_public_forms = True
        return f"published {len(titles)} titles"

    def websites(self):
        self.need("website", "is_my_compassion")
        langs = self.env["res.lang"].search([("code", "in", LANGUAGES)])
        theme = (
            self.env["ir.module.module"]
            .sudo()
            .search([("name", "=", THEME), ("state", "=", "installed")], limit=1)
        )
        made = []
        for company, code in (
            (self.main_company(), "fr_CH"),
            (self.pl_company(), "pl_PL"),
        ):
            if not company:
                continue
            websites = self.env["website"].search([("company_id", "=", company.id)])
            # The company's MyCompassion site when it has one (demo data
            # makes one), else its first website.
            site = websites.filtered("is_my_compassion")[:1] or websites[:1]
            lang = self.env["res.lang"]._lang_get(code) or self.env[
                "res.lang"
            ]._lang_get("en_US")
            if not site:
                label = company.partner_id.country_id.code or str(company.id)
                site = self.env["website"].create(
                    {
                        "name": f"MyCompassion {label}",
                        "company_id": company.id,
                        "default_lang_id": lang.id,
                        "language_ids": [(6, 0, langs.ids)],
                    }
                )
            site.write({"is_my_compassion": True, "language_ids": [(6, 0, langs.ids)]})
            if theme and site.theme_id != theme:
                theme._theme_load(site)
                site.theme_id = theme
            made.append(f"{site.id}:{site.theme_id.name or '-'}")
        return "websites " + " ".join(made)

    def payu_provider(self):
        self.need("payment.provider", "payu_gpo_pos_id")
        self.need("payment.method")
        company = self.pl_company()
        if not company:
            raise RuntimeError("no Poland company")
        providers = self.env["payment.provider"].sudo()
        provider = providers.search(
            [("code", "=", "payu_gpo"), ("company_id", "=", company.id)], limit=1
        )
        if not provider:
            source = providers.search([("code", "=", "payu_gpo")], limit=1)
            if not source:
                raise Skip("payu_gpo provider")
            provider = source.copy({"company_id": company.id, "name": "PayU (fixture)"})
        blik = (
            self.env["payment.method"]
            .sudo()
            .with_context(active_test=False)
            .search([("code", "=", "blik")], limit=1)
        )
        values = dict(FAKE_PAYU, state="test", is_published=True)
        if blik:
            values["payment_method_ids"] = [(4, blik.id)]
        provider.write(values)
        # Odoo refuses to activate a method before a provider supports it.
        if blik:
            blik.active = True
        methods = ",".join(provider.payment_method_ids.mapped("code"))
        return f"provider {provider.id} methods {methods}"

    def sale_taxes(self):
        # The charts of accounts give every new product a sales tax; a
        # donation carries none, so a gift of 50 must total 50.
        self.need("res.company", "account_sale_tax_id")
        companies = self.env["res.company"].sudo().search([])
        companies = companies.filtered("account_sale_tax_id")
        companies.account_sale_tax_id = False
        return f"removed from {len(companies)} companies"

    def funds(self):
        self.need("product.template", "my_compassion_donation_type")
        products = self.env["product.template"].sudo()
        fund = products.search(
            [("my_compassion_donation_type", "=", "fund"), ("name", "=", FUND_NAME)],
            limit=1,
        )
        if not fund:
            fund = products.create(
                {
                    "name": FUND_NAME,
                    "type": "service",
                    "sale_ok": True,
                    "company_id": False,
                    "my_compassion_donation_type": "fund",
                    "my_compassion_name": FUND_NAME,
                    "my_compassion_description": "A fund made by the fixture step.",
                }
            )
        companies = self.main_company() | self.pl_company()
        for company in companies:
            fund.with_company(company).write(
                {
                    "activate_for_my_compassion": True,
                    "my_compassion_donation_amount_low": 20,
                    "my_compassion_donation_amount_medium": 50,
                    "my_compassion_donation_amount_high": 100,
                }
            )
        return f"product {fund.id} in {len(companies)} companies"

    def child(self):
        self.need("compassion.child", "global_id")
        self.need("compassion.hold", "child_id")
        children = self.env["compassion.child"].sudo()
        child = children.search([("global_id", "=", CHILD_GLOBAL_ID)], limit=1)
        if not child:
            child = children.create(
                {
                    "global_id": CHILD_GLOBAL_ID,
                    "local_id": "XX123400001",
                    "firstname": "Ana",
                    "preferred_name": "Ana",
                    "name": CHILD_NAME,
                    "gender": "F",
                    "birthdate": (datetime.now() - timedelta(days=8 * 365)).date(),
                }
            )
        holds = self.env["compassion.hold"].sudo()
        hold = holds.search(
            [("child_id", "=", child.id), ("state", "=", "active")], limit=1
        )
        if not hold:
            hold = holds.create(
                {
                    "hold_id": "FIXTUREHOLD1",
                    "child_id": child.id,
                    "channel": "web",
                    "expiration_date": datetime.now() + timedelta(days=HOLD_DAYS),
                    "state": "active",
                }
            )
        elif hold.expiration_date < datetime.now() + timedelta(days=HOLD_DAYS - 1):
            hold.expiration_date = datetime.now() + timedelta(days=HOLD_DAYS)
        child.write({"hold_id": hold.id, "state": "N"})
        if "is_published" in child._fields:
            child.is_published = True
        return f"child {child.id} state {child.state} hold {hold.id}"

    def departed_child(self):
        self.need("compassion.child", "global_id")
        children = self.env["compassion.child"].sudo()
        child = children.search([("global_id", "=", DEPARTED_GLOBAL_ID)], limit=1)
        if not child:
            child = children.create(
                {
                    "global_id": DEPARTED_GLOBAL_ID,
                    "local_id": "XX123400002",
                    "firstname": "Ben",
                    "preferred_name": "Ben",
                    "name": "Ben Fixture",
                    "gender": "M",
                    "birthdate": (datetime.now() - timedelta(days=12 * 365)).date(),
                    "state": "F",
                }
            )
        return f"child {child.id} state {child.state}"

    def run(self):
        self.step("languages", self.languages)
        self.step("pl_company", self.make_pl_company, savepoint=False)
        self.step("currencies", self.currencies)
        self.step("websites", self.websites)
        self.step("titles", self.titles)
        self.step("payu_provider", self.payu_provider)
        self.step("sale_taxes", self.sale_taxes)
        self.step("funds", self.funds)
        self.step("child", self.child)
        self.step("departed_child", self.departed_child)
        self.env.cr.commit()
        failed = [name for name in STEPS if self.results.get(name) == "failed"]
        self.out(f"FIXTURES done, failed: {','.join(failed) or 'none'}")
        return self.results


if __name__ == "__main__" and "env" in globals():
    Fixtures(globals()["env"], out=lambda text: print(text, flush=True)).run()
