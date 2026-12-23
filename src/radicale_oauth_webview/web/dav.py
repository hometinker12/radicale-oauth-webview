"""Minimal CalDAV/CardDAV client for the Radicale features the web app uses."""

from __future__ import annotations

import hashlib
import os
import re
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator, Optional
from urllib.parse import quote, unquote, urlsplit

import requests
from defusedxml.ElementTree import fromstring

D = "DAV:"
C = "urn:ietf:params:xml:ns:caldav"
CARD = "urn:ietf:params:xml:ns:carddav"
ICAL = "http://apple.com/ns/ical/"
for _prefix, _uri in (("d", D), ("c", C), ("card", CARD), ("ical", ICAL)):
    ET.register_namespace(_prefix, _uri)

DEFAULT_COLOR = "#2f5bd3"
_COLOR_RE = re.compile(r"^#([0-9a-fA-F]{6})([0-9a-fA-F]{2})?$")
KINDS = ("calendar", "tasks", "addressbook")
# DAV privileges (RFC 3744) that allow any change.
_WRITE_PRIVILEGES = ("all", "write", "write-content", "write-properties", "bind", "unbind")
ETAG_RE = re.compile(r'"[0-9a-f]{64}"')  # the form Radicale sends
EXPORT_TIMEOUT = 60  # seconds; Radicale joins every item before it answers
IMPORT_TIMEOUT = 120  # seconds; Radicale reads and writes a whole file, storage locked


class DavError(Exception):
    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status  # of the server's answer, None when it sent none


class DavNotFound(DavError):
    """The server answered 404 for an item or collection that was asked for."""


class DavTimeout(DavError):
    """The server got a request but didn't answer in time; it may still act on it."""


class DavConflict(DavError):
    """A write was refused: the item changed or is gone, or one to create exists."""


def clean_color(value: Optional[str]) -> str:
    """Return a safe #rrggbb color (drops alpha, rejects anything else)."""
    m = _COLOR_RE.match((value or "").strip())
    return "#" + m.group(1).lower() if m else DEFAULT_COLOR


def css_class(collection_id: str) -> str:
    return "c-" + hashlib.sha256(collection_id.encode()).hexdigest()[:10]


def _segment(href: str) -> str:
    return unquote(href.rstrip("/").rsplit("/", 1)[-1])


def _if_match(etag: str) -> dict:
    # On a PUT, Radicale takes an empty If-Match for no condition and overwrites,
    # and newer Radicale versions take "*" for any version. So only an ETag in
    # Radicale's own form is sent.
    if not ETAG_RE.fullmatch(etag):
        raise ValueError("invalid ETag")
    return {"If-Match": etag}


@dataclass(frozen=True)
class Collection:
    id: str
    href: str
    name: str
    color: str
    events: bool
    tasks: bool
    contacts: bool

    @property
    def css(self) -> str:
        return css_class(self.id)

    @property
    def kind_label(self) -> str:
        if self.contacts:
            return "Address book"
        if self.events and self.tasks:
            return "Calendar + tasks"
        return "Task list" if self.tasks else "Calendar"


def _q(tag: str, ns: str = D) -> str:
    return f"{{{ns}}}{tag}"


def _xml(root: ET.Element) -> bytes:
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _time(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


class DavClient:
    def __init__(self, base_url: str, username: str, password: str, timeout: float = 15) -> None:
        self.base = base_url.rstrip("/")
        self.username = username
        self.timeout = timeout
        self.session = requests.Session()
        # Requests carry the user's Radicale credential, so they go straight to
        # base_url: ignore proxy settings (HTTP_PROXY, HTTPS_PROXY, ALL_PROXY) and
        # .netrc from the environment. A CA bundle from the environment still
        # applies to an https base_url.
        self.session.trust_env = False
        self.session.verify = (os.environ.get("REQUESTS_CA_BUNDLE")
                               or os.environ.get("CURL_CA_BUNDLE") or True)
        self.session.auth = (username, password)

    @property
    def home(self) -> str:
        return "/" + quote(self.username, safe="@+.-_") + "/"

    def _request(self, method: str, href: str, body: Optional[bytes] = None,
                 depth: Optional[str] = None, ok: tuple = (200, 201, 204, 207),
                 content_type: str = 'application/xml; charset="utf-8"',
                 headers: Optional[dict] = None,
                 timeout: Optional[float] = None) -> requests.Response:
        headers = dict(headers or {})
        if body is not None:
            headers["Content-Type"] = content_type
        if depth is not None:
            headers["Depth"] = depth
        try:
            resp = self.session.request(method, self.base + href, data=body,
                                        headers=headers, allow_redirects=False,
                                        timeout=self.timeout if timeout is None else timeout)
        except requests.RequestException as e:
            error = DavTimeout if isinstance(e, requests.ReadTimeout) else DavError
            raise error(f"cannot reach calendar server: {e.__class__.__name__}") from e
        if 300 <= resp.status_code < 400:
            # Never follow: the server would choose where the credential and the
            # request body (replayed on 307/308) go.
            raise DavError(f"{method} {href} failed: unexpected redirect "
                           f"(HTTP {resp.status_code}) from the calendar server",
                           status=resp.status_code)
        if resp.status_code not in ok:
            raise DavError(f"{method} {href} failed: HTTP {resp.status_code}",
                           status=resp.status_code)
        return resp

    @staticmethod
    def _multistatus(text: bytes) -> Iterator[tuple[str, dict]]:
        root = fromstring(text)
        for resp in root.findall(_q("response")):
            href = urlsplit(resp.findtext(_q("href"), "")).path
            props: dict = {}
            for ps in resp.findall(_q("propstat")):
                if " 200 " not in (ps.findtext(_q("status"), "") + " "):
                    continue
                prop = ps.find(_q("prop"))
                if prop is not None:
                    for child in prop:
                        props[child.tag] = child
            yield href, props

    def can_write(self) -> bool:
        """Whether the server grants these credentials any write privilege on the home.

        Raises DavError unless the answer lists the privileges, reading among them.
        """
        root = ET.Element(_q("propfind"))
        ET.SubElement(ET.SubElement(root, _q("prop")), _q("current-user-privilege-set"))
        resp = self._request("PROPFIND", self.home, _xml(root), depth="0")
        granted = {privilege.tag
                   for _, props in self._multistatus(resp.content)
                   for entry in props.get(_q("current-user-privilege-set"), ())
                   for privilege in entry}
        if _q("read") not in granted:
            raise DavError(f"PROPFIND {self.home} failed: no privileges in the answer")
        return any(_q(name) in granted for name in _WRITE_PRIVILEGES)

    # -- collections --------------------------------------------------------

    def list_collections(self) -> list[Collection]:
        root = ET.Element(_q("propfind"))
        prop = ET.SubElement(root, _q("prop"))
        for tag, ns in (("resourcetype", D), ("displayname", D),
                        ("calendar-color", ICAL), ("supported-calendar-component-set", C)):
            ET.SubElement(prop, _q(tag, ns))
        resp = self._request("PROPFIND", self.home, _xml(root), depth="1")
        home = unquote(self.home)
        result = []
        for href, props in self._multistatus(resp.content):
            if unquote(href).rstrip("/") == home.rstrip("/"):
                continue
            rtype = props.get(_q("resourcetype"))
            if rtype is None:
                continue
            is_cal = rtype.find(_q("calendar", C)) is not None
            is_card = rtype.find(_q("addressbook", CARD)) is not None
            if not (is_cal or is_card):
                continue
            comps = set()
            comp_set = props.get(_q("supported-calendar-component-set", C))
            if comp_set is not None:
                comps = {c.get("name", "").upper() for c in comp_set.findall(_q("comp", C))}
            if is_cal and not comps:
                comps = {"VEVENT", "VTODO"}
            cid = _segment(href)
            name_el = props.get(_q("displayname"))
            color_el = props.get(_q("calendar-color", ICAL))
            name = (name_el.text or "").strip() if name_el is not None else ""
            result.append(Collection(
                id=cid,
                href=href if href.endswith("/") else href + "/",
                name=name or cid,
                color=clean_color(color_el.text if color_el is not None else None),
                events=is_cal and "VEVENT" in comps,
                tasks=is_cal and "VTODO" in comps,
                contacts=is_card,
            ))
        return sorted(result, key=lambda c: (c.contacts, c.name.lower()))

    def get_collection(self, collection_id: str) -> Optional[Collection]:
        return next((c for c in self.list_collections() if c.id == collection_id), None)

    def create_collection(self, kind: str, name: str, color: str) -> str:
        if kind not in KINDS:
            raise ValueError("unknown collection type")
        cid = str(uuid.uuid4())
        href = self.home + cid + "/"
        if kind == "addressbook":
            root = ET.Element(_q("mkcol"))
            prop = ET.SubElement(ET.SubElement(root, _q("set")), _q("prop"))
            rtype = ET.SubElement(prop, _q("resourcetype"))
            ET.SubElement(rtype, _q("collection"))
            ET.SubElement(rtype, _q("addressbook", CARD))
            ET.SubElement(prop, _q("displayname")).text = name
            self._request("MKCOL", href, _xml(root), ok=(201,))
        else:
            root = ET.Element(_q("mkcalendar", C))
            prop = ET.SubElement(ET.SubElement(root, _q("set")), _q("prop"))
            ET.SubElement(prop, _q("displayname")).text = name
            ET.SubElement(prop, _q("calendar-color", ICAL)).text = clean_color(color)
            comps = ET.SubElement(prop, _q("supported-calendar-component-set", C))
            ET.SubElement(comps, _q("comp", C), name="VEVENT" if kind == "calendar" else "VTODO")
            self._request("MKCALENDAR", href, _xml(root), ok=(201,))
        return cid

    def update_collection(self, coll: Collection, name: Optional[str], color: Optional[str],
                          components: bool = False, timeout: Optional[float] = None) -> None:
        """Set the display name and color. A name of None leaves the stored one.

        With ``components``, also limit a calendar to the kinds that ``coll`` names.
        """
        root = ET.Element(_q("propertyupdate"))
        prop = ET.SubElement(ET.SubElement(root, _q("set")), _q("prop"))
        if name is not None:
            ET.SubElement(prop, _q("displayname")).text = name
        if color is not None and not coll.contacts:
            ET.SubElement(prop, _q("calendar-color", ICAL)).text = clean_color(color)
        if components and not coll.contacts:
            comps = ET.SubElement(prop, _q("supported-calendar-component-set", C))
            for component, held in (("VEVENT", coll.events), ("VTODO", coll.tasks)):
                if held:
                    ET.SubElement(comps, _q("comp", C), name=component)
        self._request("PROPPATCH", coll.href, _xml(root), timeout=timeout)

    def import_collection(self, data: bytes, events: bool, tasks: bool) -> Collection:
        """Make a new collection out of one whole iCalendar or vCard file.

        ``events`` and ``tasks`` say what an iCalendar file holds; with neither,
        the file is vCard and makes an address book. Radicale stores all of the
        file or, if it refuses any of it, nothing. The new collection has the name
        the file gives, or its id, until update_collection() sets one.
        """
        cid = str(uuid.uuid4())
        href = self.home + cid + "/"
        contacts = not (events or tasks)
        mimetype = "text/vcard" if contacts else "text/calendar"
        self._request("PUT", href, data, ok=(201,), content_type=f"{mimetype}; charset=utf-8",
                      headers={"If-None-Match": "*"}, timeout=IMPORT_TIMEOUT)
        return Collection(id=cid, href=href, name=cid, color=DEFAULT_COLOR,
                          events=events, tasks=tasks, contacts=contacts)

    def delete_collection(self, coll: Collection, timeout: Optional[float] = None) -> None:
        self._request("DELETE", coll.href, ok=(200, 204), timeout=timeout)

    def export_collection(self, coll: Collection) -> bytes:
        """The whole collection as the one iCalendar or vCard file Radicale makes of it."""
        resp = self._request("GET", coll.href, ok=(200, 404), timeout=EXPORT_TIMEOUT)
        if resp.status_code == 404:
            raise DavNotFound(f"GET {coll.href} failed: HTTP 404", status=404)
        return resp.content

    # -- items --------------------------------------------------------------

    def _calendar_query(self, href: str, component: str,
                        start: Optional[datetime] = None,
                        end: Optional[datetime] = None,
                        etags: Optional[dict] = None) -> list[tuple[str, str]]:
        root = ET.Element(_q("calendar-query", C))
        prop = ET.SubElement(root, _q("prop"))
        ET.SubElement(prop, _q("getetag"))
        ET.SubElement(prop, _q("calendar-data", C))
        outer = ET.SubElement(ET.SubElement(root, _q("filter", C)), _q("comp-filter", C), name="VCALENDAR")
        inner = ET.SubElement(outer, _q("comp-filter", C), name=component)
        if start is not None and end is not None:
            ET.SubElement(inner, _q("time-range", C), start=_time(start), end=_time(end))
        resp = self._request("REPORT", href, _xml(root), depth="1")
        items = []
        for item_href, props in self._multistatus(resp.content):
            data = props.get(_q("calendar-data", C))
            if data is not None and data.text:
                name = _segment(item_href)
                items.append((name, data.text))
                etag = props.get(_q("getetag"))
                value = "" if etag is None else etag.text or ""
                if etags is not None and ETAG_RE.fullmatch(value):
                    etags[name] = value
        return items

    def events(self, coll: Collection, start: datetime, end: datetime) -> list[tuple[str, str]]:
        return self._calendar_query(coll.href, "VEVENT", start, end)

    def todos(self, coll: Collection, etags: Optional[dict] = None) -> list[tuple[str, str]]:
        """The items that hold a task. A given ``etags`` is filled with each one's
        ETag under its name, to send back when changing it. An item without an
        ETag that can be sent back gets no entry."""
        return self._calendar_query(coll.href, "VTODO", etags=etags)

    @staticmethod
    def _item_href(coll: Collection, item: str) -> str:
        if not item or "/" in item or item in (".", ".."):
            raise ValueError("invalid item name")
        return coll.href + quote(item)

    def get_item(self, coll: Collection, item: str) -> str:
        return self.get_item_with_etag(coll, item)[0]

    def get_item_with_etag(self, coll: Collection, item: str) -> tuple[str, str]:
        """The item's text and the ETag to send back when changing it."""
        href = self._item_href(coll, item)
        resp = self._request("GET", href, ok=(200, 404))
        if resp.status_code == 404:
            raise DavNotFound(f"GET {href} failed: HTTP 404", status=404)
        return resp.text, resp.headers.get("ETag", "")

    def _stored_etag(self, coll: Collection, item: str) -> Optional[str]:
        """The stored item's ETag, or None if there is no such item."""
        try:
            return self.get_item_with_etag(coll, item)[1]
        except DavNotFound:
            return None

    def put_item(self, coll: Collection, item: str, ics: str,
                 etag: Optional[str] = None) -> None:
        """Create an item, or with an ETag replace that version of it.

        Raises DavConflict, and stores nothing, if the item to create already
        exists, or the version to replace has changed or is gone, alone or with
        its calendar. Other refusals are a plain DavError, among them a UID that
        another item has, an item over Radicale's size limit and a create in a
        calendar that is gone.
        """
        href = self._item_href(coll, item)
        condition = {"If-None-Match": "*"} if etag is None else _if_match(etag)
        try:
            self._request("PUT", href, ics.encode("utf-8"), ok=(201, 204),
                          content_type="text/calendar; charset=utf-8", headers=condition)
        except DavError as e:
            # Radicale also answers 412 for an item over its size limit, and 409
            # for a taken UID or a missing calendar. So look at what is stored:
            # for a create etag is None, which only a missing item matches.
            if e.status in (409, 412) and self._stored_etag(coll, item) != etag:
                raise DavConflict(str(e), status=e.status) from e
            raise

    def delete_item(self, coll: Collection, item: str, etag: str) -> None:
        """Delete that version of an item; DavConflict if it changed or is gone."""
        href = self._item_href(coll, item)
        resp = self._request("DELETE", href, ok=(200, 204, 404, 412), headers=_if_match(etag))
        if resp.status_code in (404, 412):
            raise DavConflict(f"DELETE {href} failed: HTTP {resp.status_code}",
                              status=resp.status_code)
