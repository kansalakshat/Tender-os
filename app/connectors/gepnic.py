"""Generic connector for the e-procurement portals running NIC's GePNIC engine.

They share one page design, so one connector serves all of them -- but each is a
**separate domain with its own robots.txt**. Subclassing this class is therefore not
enough to make a portal run: the domain must also be in config/approved_sources.yaml,
or BaseConnector.run refuses.

Scope note (rule #3): by December 2026 every GePNIC portal had been rebuilt as a
JavaScript site. Active Tenders, Tenders by Closing Date, by Organisation and by
Location all ask for an image CAPTCHA, so all of them are off-limits. The home page
shows a "Latest Tenders" table with no CAPTCHA, and that is the only thing read here.
The old address (FrontEndListTendersbyDate) answers "session has expired" with HTTP
200, which the previous version of this file took for an empty list.

Like cppp.py, it reads the table a visitor sees, in a real browser; the page's own data
service takes a token and is never called directly.

Ceiling: the table holds the 10 newest tenders, with no tender id, buyer or published
date. One visit a day therefore misses nearly everything on a busy portal, so
portal_watch.py visits often (see listpage.py).
"""
from __future__ import annotations

from .cppp import parse_dt
from .listpage import ListPageConnector, need

# The header and the rows are two tables, the second right after the first. The
# corrigendum list beside it has the same shape, hence the match on the header.
LATEST_ROWS = """() => {
  const tables = [...document.querySelectorAll('table')];
  const head = tables.findIndex(t =>
    /^\\s*Tender Title/i.test(t.querySelector('thead')?.textContent || ''));
  if (head < 0 || !tables[head + 1]) return [];
  return [...tables[head + 1].querySelectorAll('tbody tr')]
    .map(tr => [...tr.children].map(td => td.textContent.trim()));
}"""


def parse_row(cells: list[str]) -> dict | None:
    """One home-page row: title, reference no., closing, opening."""
    if len(cells) < 4 or not (cells[0] or cells[1]):
        return None
    title, ref, closing, opening = (" ".join(c.split()) for c in cells[:4])
    closes = parse_dt(closing)
    return {"title": title or ref, "reference_no": ref, "closing": closing, "opening": opening,
            "deadline": closes.date().isoformat() if closes else None}


def read_latest(page, base_url: str) -> list[dict]:
    """The portal's Latest Tenders. The table keeps closed tenders on a quiet portal,
    so it is never empty while the page works."""
    page.goto(f"{base_url}/", wait_until="domcontentloaded", timeout=60_000)
    page.wait_for_function(f"({LATEST_ROWS})().length > 0", timeout=45_000)
    return need([r for r in map(parse_row, page.evaluate(LATEST_ROWS)) if r],
                f"{base_url} Latest Tenders")


class GePNICConnector(ListPageConnector):
    """Base for a GePNIC instance. Subclasses set source_name, base_url and buyer."""

    @classmethod
    def read(cls, page) -> list[dict]:
        return read_latest(page, cls.base_url)


# Every GePNIC instance read: class name -> (source_name, host, buyer).
#
# A domain listed here still does NOTHING on its own: BaseConnector.run looks it
# up in config/approved_sources.yaml and refuses if it is absent. That file, not
# this table, is the compliance gate -- this one only spares us 45 near-identical
# class bodies.
STATE_INSTANCES: dict[str, tuple[str, str, str | None]] = {
    # class name                   source_name                    host                       buyer
    "MPTendersConnector":          ("MP eProcurement",            "mptenders.gov.in",        None),
    "HPTendersConnector":          ("HP eProcurement",            "hptenders.gov.in",        None),
    "RajasthanTendersConnector":   ("Rajasthan eProcurement",     "eproc.rajasthan.gov.in",  None),
    "WBTendersConnector":          ("WB eProcurement",            "wbtenders.gov.in",        None),
    "TNTendersConnector":          ("TN eProcurement",            "tntenders.gov.in",        None),
    "KeralaTendersConnector":      ("Kerala eProcurement",        "etenders.kerala.gov.in",  None),
    "AssamTendersConnector":       ("Assam eProcurement",         "assamtenders.gov.in",     None),
    "HaryanaTendersConnector":     ("Haryana eProcurement",       "etenders.hry.nic.in",     None),
    "PunjabTendersConnector":      ("Punjab eProcurement",        "eproc.punjab.gov.in",     None),
    "UPTendersConnector":          ("UP eProcurement",            "etender.up.nic.in",       None),
    "UttarakhandTendersConnector": ("Uttarakhand eProcurement",   "uktenders.gov.in",        None),
    "ManipurTendersConnector":     ("Manipur eProcurement",       "manipurtenders.gov.in",   None),
    "TripuraTendersConnector":     ("Tripura eProcurement",       "tripuratenders.gov.in",   None),
    "ArunachalTendersConnector":   ("Arunachal eProcurement",     "arunachaltenders.gov.in", None),
    "OdishaTendersConnector":      ("Odisha eProcurement",        "tendersodisha.gov.in",    None),
    "JharkhandTendersConnector":   ("Jharkhand eProcurement",     "jharkhandtenders.gov.in", None),
    "DNHTendersConnector":         ("DNH eProcurement",           "dnhtenders.gov.in",       None),
    "ChandigarhTendersConnector":  ("Chandigarh eProcurement",    "etenders.chd.nic.in",     None),
    "DefenceProcConnector":        ("Defence Procurement",        "defproc.gov.in",          None),
    "DelhiTendersConnector":       ("Delhi eProcurement",         "govtprocurement.delhi.gov.in", None),
    "MaharashtraTendersConnector": ("Maharashtra eProcurement",   "mahatenders.gov.in",      None),
    "JKTendersConnector":          ("J&K eProcurement",           "jktenders.gov.in",        None),
    "GoaTendersConnector":         ("Goa eProcurement",           "eprocure.goa.gov.in",     None),
    "MeghalayaTendersConnector":   ("Meghalaya eProcurement",     "meghalayatenders.gov.in", None),
    "MizoramTendersConnector":     ("Mizoram eProcurement",       "mizoramtenders.gov.in",   None),
    "NagalandTendersConnector":    ("Nagaland eProcurement",      "nagalandtenders.gov.in",  None),
    "SikkimTendersConnector":      ("Sikkim eProcurement",        "sikkimtender.gov.in",     None),
    "LadakhTendersConnector":      ("Ladakh eProcurement",        "tenders.ladakh.gov.in",   None),
    "PuducherryTendersConnector":  ("Puducherry eProcurement",    "pudutenders.gov.in",      None),
    "AndamanTendersConnector":     ("Andaman eProcurement",       "eprocure.andamannicobar.gov.in", None),
    "LakshadweepTendersConnector": ("Lakshadweep eProcurement",   "tendersutl.gov.in",       None),
    "DamanDiuTendersConnector":    ("Daman & Diu eProcurement",   "ddtenders.gov.in",        None),
    "PMGSYTendersConnector":       ("PMGSY eProcurement",         "pmgsytenders.gov.in",     None),
    "CPSETendersConnector":        ("CPSE eTenders",              "etenders.gov.in",         None),
    "CoalIndiaConnector":          ("Coal India eProcurement",    "coalindiatenders.nic.in", "Coal India Limited"),
    "IndianOilConnector":          ("IndianOil eProcurement",     "iocletenders.nic.in",     "Indian Oil Corporation Limited"),
    "NTPCConnector":               ("NTPC eProcurement",          "eprocurentpc.nic.in",     "NTPC Limited"),
    "BHELConnector":               ("BHEL eProcurement",          "eprocurebhel.co.in",      "Bharat Heavy Electricals Limited"),
    "BELConnector":                ("BEL eProcurement",           "eprocurebel.co.in",       "Bharat Electronics Limited"),
    "BEMLConnector":               ("BEML eProcurement",          "eprocurebeml.nic.in",     "BEML Limited"),
    "MazagonDockConnector":        ("Mazagon Dock eProcurement",  "eprocuremdl.nic.in",      "Mazagon Dock Shipbuilders Limited"),
    "GRSEConnector":               ("GRSE eProcurement",          "eprocuregrse.co.in",      "Garden Reach Shipbuilders & Engineers Limited"),
    "HSLConnector":                ("HSL eProcurement",           "eprocurehsl.nic.in",      "Hindustan Shipyard Limited"),
    "GoaShipyardConnector":        ("Goa Shipyard eProcurement",  "eprocuregsl.nic.in",      "Goa Shipyard Limited"),
    "MIDHANIConnector":            ("MIDHANI eProcurement",       "eprocuremidhani.nic.in",  "Mishra Dhatu Nigam Limited"),
}

for _name, (_source, _host, _buyer) in STATE_INSTANCES.items():
    globals()[_name] = type(
        _name,
        (GePNICConnector,),
        {
            "source_name": _source,
            "base_url": f"https://{_host}",
            "buyer": _buyer,
            "__module__": __name__,
            "__doc__": f"{_source} -- https://{_host}. Approval: config/approved_sources.yaml.",
        },
    )

__all__ = ["GePNICConnector", "STATE_INSTANCES", "parse_row", "read_latest",
           *STATE_INSTANCES]
