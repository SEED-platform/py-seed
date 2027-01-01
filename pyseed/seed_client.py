"""
SEED Platform (TM), Copyright (c) Alliance for Energy Innovation, LLC, and other contributors.
See also https://github.com/seed-platform/py-seed/main/LICENSE
"""

import copy
import io
import json
import logging
import math
import re
import time
from collections import Counter
from csv import DictReader
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
from openpyxl import Workbook

from pyseed.analyses import ANALYSIS_SERVICES
from pyseed.exceptions import SEEDError, SEEDVersionError
from pyseed.meter_utils import annual_energy_from_meter_data, meter_country, meter_usage_needs_country
from pyseed.seed_client_base import SEEDReadWriteClient, _URLArgError
from pyseed.utils import read_map_file

logger = logging.getLogger(__name__)

SITE_EUI_COMMON_NAMES = [
    "total_site_eui",
    "total site eui",
    "site_eui",
    "site eui",
    "Site EUI",
    "Site Energy Use Intensity",
]

# Minimum connected-SEED-instance (see `/api/version/`, exposed via `instance_information()`)
# versions required for newer property analytics endpoints. Both features merged upstream
# after the SEED `develop` branch's version was already bumped to (the still-unreleased, as
# of writing) 3.4.0, so a connected instance reporting exactly 3.4.0 is not guaranteed to be a
# tagged release that includes them. Both gates therefore require a version *strictly greater
# than* 3.4.0 (i.e. exclusive), not `>= 3.4.0`:
#   - Property column summary (v4 `properties/column_summary`): merged upstream in
#     https://github.com/SEED-platform/seed/pull/5262.
#   - ESPM Data Explorer benchmark data (`benchmark_data/site_eui`): proposed upstream in
#     https://github.com/SEED-platform/seed/pull/5270, which is not yet merged as of writing.
# Update these tuples once the corresponding SEED release is tagged.
MIN_SEED_VERSION_FOR_COLUMN_SUMMARY = (3, 4, 0)
MIN_SEED_VERSION_FOR_BENCHMARK_DATA = (3, 4, 0)

# Organization settings that hold credentials. GET /api/v3/organizations/{id}/ returns
# them decrypted: on current SEED to users at the organization's root access level (and
# superusers), and on SEED 3.4.1 and earlier to every member.
ORGANIZATION_SECRET_SETTINGS = frozenset(
    {
        "mapquest_api_key",
        "better_analysis_api_key",
        "at_organization_token",
        "audit_template_password",
    }
)

# The settings that SEED's save_settings reads and GET /api/v3/organizations/{id}/ returns.
# save_settings resets most settings that are left out of a request (to defaults, False,
# or empty), so update_organization_settings always sends all of them.
ORGANIZATION_SETTINGS = (
    "name",
    "display_units_eui",
    "display_units_ghg",
    "display_units_ghg_intensity",
    "display_units_water_use",
    "display_units_wui",
    "display_units_area",
    "display_decimal_places",
    "display_meter_units",
    "display_meter_water_units",
    "thermal_conversion_assumption",
    "geocoding_enabled",
    "public_feed_enabled",
    "public_feed_labels",
    "public_geojson_enabled",
    "property_display_field",
    "taxlot_display_field",
    "new_user_email_from",
    "new_user_email_subject",
    "new_user_email_content",
    "new_user_email_signature",
    "default_reports_x_axis_options",
    "default_reports_y_axis_options",
    "comstock_enabled",
    "audit_template_user",
    "audit_template_tracking_id_name",
    "audit_template_tracking_id_field",
    "mapquest_api_key",
    "better_analysis_api_key",
    "at_organization_token",
    "audit_template_password",
    "audit_template_report_type",
    "audit_template_status_types",
    "audit_template_city_id",
    "audit_template_export_meters",
    "audit_template_export_measures",
    "audit_template_export_federal",
    "audit_template_federal_agency",
    "audit_template_conditional_import",
    "audit_template_sync_enabled",
    "salesforce_enabled",
    "max_data_charted",
    "bb_salesforce_enabled",
    "require_2fa",
    "ubid_threshold",
)

# Settings that save_settings accepts but GET does not return. SEED keeps them when they
# are left out, so they are only sent when they are being changed.
ORGANIZATION_WRITE_ONLY_SETTINGS = ("query_threshold", "public_fields")

# Settings holding a {meter type: unit} dict. save_settings replaces the whole dict, so
# update_organization_settings merges a change into the current units instead.
ORGANIZATION_METER_UNIT_SETTINGS = ("display_meter_units", "display_meter_water_units")

# Settings that GET returns as column objects but save_settings takes as column IDs.
ORGANIZATION_AXIS_SETTINGS = ("default_reports_x_axis_options", "default_reports_y_axis_options")

# save_settings adds this line to new_user_email_content when the content has no sign-up link.
NEW_USER_EMAIL_SIGN_UP_LINE = "\n\nSign up here: {{sign_up_link}}"

# The most elements SEED's bulk element endpoint takes in one request.
ELEMENTS_BULK_MAX = 1000


def _bulk_elements_error(exc: SEEDError) -> SEEDError | SEEDVersionError:
    """Return the error upsert_elements_bulk raises in place of a failed request, without the batch.

    A SEED without the bulk endpoint answers 405 (its element lookup route takes "bulk" as an
    element id) or 404 "Endpoint could not be found". The endpoint's own 404 means a property or
    an existing element is outside the user's access level, so it stays a SEEDError.
    """
    if exc.status_code == 405 or (exc.status_code == 404 and exc.error == "Endpoint could not be found"):
        return SEEDVersionError(
            feature="bulk element upsert (POST /api/v3/elements/bulk/)",
            required_version="develop from 2026-10-06 (commit 4cd160ea1); no release includes it yet",
            reference="https://github.com/SEED-platform/seed/pull/5345",
        )
    # A SEEDError lists the request's arguments, which here are the whole batch.
    return SEEDError(exc.error, url=exc.url, caller=exc.caller, verb=exc.verb, status_code=exc.status_code)


def _axis_column_ids(options: list | None) -> list[int]:
    """Return report axis options as the column IDs save_settings expects.

    Raises:
        ValueError: If ``options`` is not a list, or an option is neither a column ID nor
            a column object with an ``id``.
    """
    if options is None:
        return []
    if not isinstance(options, (list, tuple)):
        # ValueError like every other invalid option, which is what update_organization_settings documents.
        raise ValueError(f"Report axis options must be a list of column IDs or columns, not {type(options).__name__}")  # noqa: TRY004
    ids: list[int] = []
    for option in options:
        value = option.get("id") if isinstance(option, dict) else option
        if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).strip().isdigit():
            raise ValueError(f"Report axis options must be column IDs or columns with an id, not {option!r}")
        ids.append(int(value))
    return ids


def _comparable_setting(key: str, value: Any) -> Any:
    """Return a setting in a form that can be compared before and after a save."""
    if key in ORGANIZATION_AXIS_SETTINGS:
        return sorted(set(_axis_column_ids(value)))
    return value


# Sent values SEED replaces when it saves them, so they cannot be compared with what it keeps.
_UNCOMPARABLE = object()

# What update_organization_settings says in place of SEED's answer to a failed request
# when that answer could include a credential.
_WITHHELD_ANSWER = "SEED's answer is left out because it could include the organization's credentials"

# What update_organization_settings says when a save's outcome is unknown.
_SAVE_UNCONFIRMED = "Could not tell whether SEED saved the organization's settings"

# How _check_response starts the message of a SEEDError that holds SEED's whole response.
_WHOLE_RESPONSE_ERROR_PREFIX = "Unknown SEED Error "


def _save_settings_error(error: Any, *organizations: dict[str, Any]) -> str:
    """Return the message for a failed save_settings: SEED's own, unless it could hold a credential.

    SEED's own messages explain what to fix, such as an invalid ``ubid_threshold``, so they
    are kept. When SEED's response has no message, the error holds the whole response,
    which could echo the organization it was sent, so a fixed message replaces it, as it
    does a message that is not text or that holds a credential of ``organizations``, as is,
    trimmed, or escaped.
    """
    if not isinstance(error, str) or error.startswith(_WHOLE_RESPONSE_ERROR_PREFIX):
        return _WITHHELD_ANSWER
    for organization in organizations:
        for key in ORGANIZATION_SECRET_SETTINGS:
            credential = organization.get(key)
            if not isinstance(credential, str):
                continue
            for value in {credential, credential.strip()}:
                if value and any(form in error for form in (value, repr(value)[1:-1], json.dumps(value)[1:-1])):
                    return _WITHHELD_ANSWER
    return error


def _unanswered_settings_error(verb: str, outcome: str, reason: str) -> SEEDError:
    """Return the error update_organization_settings raises when SEED's answer is missing or unusable.

    Only ``reason``, such as an exception's type, is kept: the exception of a failed
    request (such as a ``ConnectionError``) keeps the request it sent, the exception of an
    answer that is not valid JSON keeps the answer's text in ``doc``, and an answer that
    is not JSON, such as a proxy's sign-in page, is not SEED's. The first two can hold the
    organization's credentials.
    """
    return SEEDError(
        f"{outcome} ({reason}). The details are left out because they could include the organization's credentials",
        caller="SeedClient.update_organization_settings",
        verb=verb,
    )


def _is_text_answer(result: Any) -> bool:
    """Return whether a client call's result is py-seed's stand-in for an answer that is not JSON.

    SEEDBaseClient._get_result returns a 2xx answer that is not JSON, such as a proxy's
    sign-in page, as ``{"status": "success", "content": <the answer's bytes>}``.
    """
    return not isinstance(result, dict) or isinstance(result.get("content"), (bytes, bytearray))


def _organization_problem(organization: Any, org_id: Any) -> str | None:
    """Return why a read's result cannot be used as the organization, or None if it can.

    SEEDBaseClient._get_result returns the whole JSON answer when it has no
    ``organization``, and a stand-in for an answer that is not JSON (see
    ``_is_text_answer``), so the result must be a dict with the organization's own ID.
    update_organization_settings converts the report axis options and merges the meter
    units while it holds the decrypted credentials, so those are checked here too, where
    a failure does not leave the credentials in a traceback.
    """
    if _is_text_answer(organization) or str(organization.get("id")) != str(org_id):
        return "SEED's answer was not the organization"
    for key in ORGANIZATION_AXIS_SETTINGS:
        try:
            _axis_column_ids(organization.get(key))
        except ValueError:
            return f"SEED's {key} are not column IDs or columns with an id"
    for key in ORGANIZATION_METER_UNIT_SETTINGS:
        if organization.get(key) is not None and not isinstance(organization.get(key), dict):
            return f"SEED's {key} is not a dict of meter type to unit"
    return None


def _settings_client(client: SEEDReadWriteClient) -> SEEDReadWriteClient:
    """Return the copy of ``client`` that one update_organization_settings call makes every request with.

    Each request takes its URL and ``organization_id`` from the client's ``org_id``, which
    other code can change while the update runs, such as ``get_org_by_name(...,
    set_org_id=True)`` on another thread sharing the client. The copy keeps the organization
    the update began with, so one organization's settings and credentials are never saved
    to another, and both reads are checked against that organization.

    On the copy, an answer with no content (HTTP 204) gives ``{}``. SEED always answers a
    save with content, and SEEDBaseClient._get_result would make up ``{"status":
    "success"}`` for a 204, which would read as a confirmed save.
    """
    pinned = copy.copy(client)
    get_result = pinned._get_result

    def _get_result_without_made_up_success(response: requests.Response, *args: Any, **kwargs: Any) -> Any:
        if response.status_code == 204:
            return {}
        return get_result(response, *args, **kwargs)

    pinned._get_result = _get_result_without_made_up_success
    return pinned


def _get_organization_or_error(client: SEEDReadWriteClient, outcome: str) -> dict | SEEDError:
    """Return the full organization for update_organization_settings, or the error to raise.

    ``client`` is the update's pinned client (see ``_settings_client``), and ``outcome``
    says what a failure means for the save. An error from SEED keeps its HTTP status but
    not its answer: that answer could be the whole response, holding the organization, and
    once the settings are saved there are no credentials left to check a message against.
    An answer that is not this organization, or whose report axis options or meter units
    are not in the form SEED sends, is an error too (see ``_organization_problem``). The
    error is returned rather than raised so that the caller raises it outside any except
    block, without the original exception as its context, and can drop the credentials it
    holds first.
    """
    try:
        # As SeedClient.get_organization(brief=False) does, but with the pinned client.
        organization = client.get(client.org_id, endpoint="organizations", data_name="organization", brief="false")
    except SEEDError as exc:
        return SEEDError(f"{outcome}. {_WITHHELD_ANSWER}", url=exc.url, caller=exc.caller, verb=exc.verb, status_code=exc.status_code)
    except requests.RequestException as exc:
        return _unanswered_settings_error("GET", outcome, type(exc).__name__)
    problem = _organization_problem(organization, client.org_id)
    if problem is not None:
        return _unanswered_settings_error("GET", outcome, problem)
    return organization


def _save_settings_or_error(client: SEEDReadWriteClient, body: dict[str, Any], current: dict[str, Any]) -> SEEDError | None:
    """Send ``body`` to save_settings with the update's pinned client, returning the error to raise unless SEED confirms the save.

    SEED answers a save with ``{"status": "success"}``; anything else, such as a proxy's
    sign-in page or an empty answer, does not show that the settings were saved. The error
    is returned rather than raised so that the caller raises it outside any except block,
    without the original exception, which holds the request and its decrypted
    credentials, as its context.
    """
    try:
        answer = client.put(
            None,
            required_pk=False,
            endpoint="organizations_save_settings",
            url_args={"PK": client.org_id},
            data_name="all",
            json={"organization": body},
        )
    except SEEDError as exc:
        if exc.status_code is not None and 200 <= exc.status_code < 300:
            # SEED never answers a save with a 2xx error, so py-seed's response check made
            # this one from an answer that is not SEED's, such as an empty 200.
            return _unanswered_settings_error("PUT", _SAVE_UNCONFIRMED, "SEED's answer did not confirm the save")
        # A SEEDError lists the request's arguments, so keep only SEED's message, and
        # only when it holds none of the credentials.
        return SEEDError(
            _save_settings_error(exc.error, current, body), url=exc.url, caller=exc.caller, verb=exc.verb, status_code=exc.status_code
        )
    except requests.RequestException as exc:
        return _unanswered_settings_error("PUT", _SAVE_UNCONFIRMED, type(exc).__name__)
    if _is_text_answer(answer) or answer.get("status") != "success":
        return _unanswered_settings_error("PUT", _SAVE_UNCONFIRMED, "SEED's answer did not confirm the save")
    return None


def _expected_setting(key: str, sent: Any) -> Any:
    """Return the value SEED should hold after saving ``sent``, comparable with ``_comparable_setting``."""
    if key.startswith("new_user_email_") and not sent:
        # SEED stores its default text for a blank invitation email setting.
        return _UNCOMPARABLE
    if key == "new_user_email_content" and isinstance(sent, str) and "{{sign_up_link}}" not in sent:
        return sent + NEW_USER_EMAIL_SIGN_UP_LINE
    if key in ORGANIZATION_SECRET_SETTINGS:
        # SEED clears a credential sent as null, and trims every one but the password.
        if sent is None:
            return ""
        if isinstance(sent, str) and key != "audit_template_password":
            return sent.strip()
    return _comparable_setting(key, sent)


class SeedClientWrapper:
    """This is a wrapper around the SEEDReadWriteClient. If you need access
    to the READOnly client, or the OAuth client, then you will need to create another class"""

    def __init__(
        self,
        organization_id: int,
        connection_params: dict | None = None,
        connection_config_filepath: str | Path | None = None,
    ) -> None:
        """wrapper around SEEDReadWriteClient.

        Args:
            organization_id (int): SEED organization ID
            connection_params (dict, optional): parameters to connect to SEED. Defaults to None. If using, then must contain the following:
                {
                    "name": "not used - can be any string",
                    "base_url": "http://127.0.0.1",
                    "username": "user@somedomain.com",
                    "api_key": "1b5ea1ee220c8628789c61d66253d90398e6ad03",
                    "port": 8000,
                    "use_ssl": false
                }
            connection_config_filepath (str | Path, optional): path to the parameters (JSON file). Defaults to None.

        Raises:
            ValueError: if neither connection_params nor connection_config_filepath is given
            FileNotFoundError: if connection_config_filepath does not exist
        """
        if not connection_params and not connection_config_filepath:
            raise ValueError("Must provide either connection_params or connection_config_filepath")

        # favor the connection params over the config file
        self.payload = {}
        if connection_params:
            # the connection params are simply squashed on SEEDReadWriteClient init
            self.payload = connection_params
        elif connection_config_filepath:
            self.payload = SeedClientWrapper.read_connection_config_file(connection_config_filepath)
            # read in from config file

        self.client = SEEDReadWriteClient(organization_id, **self.payload)

    @classmethod
    def read_connection_config_file(cls, filepath: str | Path) -> dict:
        """Read in the connection config file and return the connection params. This
        file can be mostly created by calling the following from the SEED root directory:

        ./manage.py create_test_user_json --username user@seed-platform.org --host http://localhost:80 --pyseed --file api_test_user.json

        Content must contain:
            {
                "name": "not used - can be any string",
                "base_url": "http://127.0.0.1",
                "username": "user@somedomain.com",
                "api_key": "1b5ea1ee220c8628789c61d66253d90398e6ad03",
                "port": 8000,
                "use_ssl": false,
                "seed_org_name": "test-org"
            }

        Args:
            filepath (str | Path): path to the connection config file
        """
        filepath = Path(filepath)
        if not filepath.exists():
            raise FileNotFoundError(f"Cannot find connection config file: {filepath!s}")

        connection_params = None
        with open(filepath) as f:
            connection_params = json.load(f)
        return connection_params


class SeedClient(SeedClientWrapper):
    """SEED Client with several property related
    helper methods implemented."""

    def __init__(
        self,
        organization_id: int,
        connection_params: dict | None = None,
        connection_config_filepath: str | Path | None = None,
    ) -> None:
        super().__init__(organization_id, connection_params, connection_config_filepath)

        # set org if you can
        if self.payload and self.payload.get("seed_org_name", None):
            self.get_org_by_name(self.payload["seed_org_name"], set_org_id=True)

    def get_org_id(self) -> int:
        """Return the org ID that is set"""
        return self.client.org_id

    def get_org_by_name(self, org_name: str, set_org_id: bool = False) -> dict:
        """Set the current organization by name.

        Args:
            org_name (str): name of the organization to set
            set_org_id (bool): set the org_id on the object for later use. Defaults to None.

        Returns:
            dict: {
                    org data
                }
        """
        orgs = self.get_organizations()
        for org in orgs:
            if org["name"] == org_name:
                if set_org_id:
                    self.client.org_id = org["id"]
                return org

        raise ValueError(f"Organization '{org_name}' not found")

    def instance_information(self) -> dict:
        """Return the instance information.

        Returns:
            dict: instance information
        """
        # http://localhost:8000/api/version/
        # add in URL to the SEED instance
        # add in username (but not the password/api key)
        info = self.client.get(None, required_pk=False, endpoint="version", data_name="all")
        info["host"] = self.client.base_url
        info["username"] = self.client.username
        return info

    @staticmethod
    def _parse_seed_version(version_string: str | None) -> tuple[int, ...]:
        """Parse a SEED ``x.y.z`` version string (as returned by ``/api/version/``) into a
        tuple of ints suitable for comparison, e.g. ``"3.4.0"`` -> ``(3, 4, 0)``.
        """
        parts = re.findall(r"\d+", version_string or "")
        if not parts:
            raise ValueError(f"Could not parse SEED version string: {version_string!r}")
        return tuple(int(part) for part in parts)

    def _connected_seed_version(self) -> tuple[int, ...]:
        """Return the connected SEED instance's version as a comparable tuple.

        The result is cached on the client instance to avoid an extra API call on every
        version-gated method invocation.
        """
        cached_version = getattr(self, "_cached_seed_version", None)
        if cached_version is None:
            info = self.instance_information()
            cached_version = self._parse_seed_version(info.get("version"))
            self._cached_seed_version = cached_version
        return cached_version

    def _require_min_seed_version(
        self,
        min_version: tuple[int, ...],
        feature: str,
        reference: str | None = None,
        inclusive: bool = True,
    ) -> None:
        """Raise SEEDVersionError if the connected SEED instance doesn't meet ``min_version``.

        Args:
            min_version: minimum required (major, minor, patch) version tuple.
            feature: human readable feature/method name to include in the error message.
            reference: optional URL (e.g. a SEED PR) documenting the requirement.
            inclusive: if True, the connected version must be >= min_version; if False, it
                must be strictly greater than min_version (useful for features that ship in
                an as-yet-untagged release after min_version).
        """
        current_version = self._connected_seed_version()
        meets_requirement = current_version >= min_version if inclusive else current_version > min_version
        if not meets_requirement:
            comparator = ">=" if inclusive else ">"
            required_version = f"{comparator} {'.'.join(str(part) for part in min_version)}"
            current_version_str = ".".join(str(part) for part in current_version)
            warning_message = (
                f"'{feature}' requires SEED version {required_version} but the connected SEED "
                f"instance reports version {current_version_str}. Blocking this call."
            )
            if reference:
                warning_message = f"{warning_message} See {reference}"
            logger.warning(warning_message)
            raise SEEDVersionError(
                feature=feature,
                required_version=required_version,
                current_version=current_version_str,
                reference=reference,
            )

    def get_users(self) -> dict:
        """Get a list of users visible to the current user

        Returns:
            dict: { "users": [{
                        "email": "abc@def.com",
                        "user_id": 1
                        }]}
        """
        users = self.client.list(endpoint="users")
        return users

    def get_organizations(self, brief: bool = True) -> dict:
        """Get a list organizations (that one is allowed to view)

        Args:
            brief (bool, optional): if True, then only return the organization id with some other basic info. Defaults to True.
        Returns:
            dict: [
                {
                    "name": "test-org",
                    "org_id": 1,
                    "parent_id": null,
                    "is_parent": true,
                    "id": 1,
                    "user_role": "owner",
                    "display_decimal_places": 2
                },
                ...
            ]
        """
        orgs = self.client.list(
            endpoint="organizations",
            data_name="organizations",
            brief="true" if brief else "false",
        )
        return orgs

    def get_user_id(self, username: str) -> int | None:
        """Get the user ID for the given username

        Args:
            username (str): username to get the ID for

        Returns:
            int: user ID
        """
        for user in self.get_users()["users"]:
            # compare string case insensitive
            if user["email"].lower() == username.lower():
                return user["user_id"]

        return None

    def create_organization(self, org_name: str, allow_exist: bool = False) -> dict:
        """Create an organization with the given name

        Args:
            org_name (str): name of the organization to create
            allow_exist (bool, optional): if True, then do not raise an exception if exists. Defaults to False.

        Returns:
            dict: {
                    'status': 'success',
                    'message': 'Organization created',
                    'organization': {
                        'name': 'NEW ORG',
                        'org_id': 17,
                        'id': 17,
                        'number_of_users': 1,
                        'user_is_owner': True,
                        'user_role': 'owner',
                        'owners': [...],
                        'sub_orgs': [...],
                        'is_parent': True,
                        'parent_id': 17,
                        ...
                        'display_units_eui': 'kBtu/ft**2/year',
                        'cycles': [...],
                        'created': '2024-06-13',
                        'mapquest_api_key': '',

                    }
                }
        """
        # see if the organization already exists
        orgs = self.get_organizations()
        for org in orgs:
            if org["name"].lower() == org_name.lower():
                if allow_exist:
                    # then match the response of the existing org
                    return {
                        "status": "success",
                        "message": "Organization already exists",
                        "organization": org,
                    }
                else:
                    raise ValueError(f"Organization '{org_name}' already exists")

        username = self.client.username
        if not username:
            raise ValueError("A username is required to create an organization")
        user_id = self.get_user_id(username)

        payload = {
            "user_id": user_id,
            "organization_name": org_name,
        }
        org = self.client.post(endpoint="organizations", json=payload)
        return org

    def get_organization(self, brief: bool = False) -> dict:
        """Return the current organization and its settings.

        The full (not brief) organization includes the decrypted credentials in
        ``ORGANIZATION_SECRET_SETTINGS``: on current SEED for users at the root access
        level and superusers, and on SEED 3.4.1 and earlier for every member. Do not log
        or display the result as is.

        Args:
            brief (bool, optional): Return only the organization's name, IDs, role,
                display fields, and access level names. Defaults to False.

        Returns:
            dict: {
                "name": "Example Organization",
                "id": 1,
                "property_display_field": "custom_id_1",
                "display_meter_units": {"Electric - Grid": "kWh (thousand Watt-hours)", ...},
                "geocoding_enabled": False,
                "access_level_names": ["Agency", "Campus"],
                "cycles": [{"name": "2024 Calendar Year", "cycle_id": 2, "num_properties": 0, "num_taxlots": 0}],
                ...
            }
        """
        return self.client.get(
            self.client.org_id,
            endpoint="organizations",
            data_name="organization",
            # SEED parses this with json.loads, so it must be lowercase
            brief="true" if brief else "false",
        )

    def update_organization_settings(self, changes: dict[str, Any]) -> dict:
        """Change some of the current organization's settings and leave the rest as they are.

        SEED's ``PUT /api/v3/organizations/{id}/save_settings/`` is not a partial update:
        it resets most settings that a request leaves out, for example turning geocoding
        on and Audit Template sync off. This method therefore reads the full
        organization, applies the changes to every setting in ``ORGANIZATION_SETTINGS``,
        sends them all back, and reads the organization again to see what SEED kept.

        - Credentials are sent back with the values SEED returned, which keeps them as
          they are on every SEED version. They appear in the result only if ``changes``
          includes them, and never in an error this method raises.
        - Report axis options may be given as column IDs or as the column objects GET
          returns; SEED is sent the IDs.
        - SEED stores its default text for a blank invitation email setting, so those are
          not checked for ``ignored``. It also adds a sign-up link line to
          ``new_user_email_content`` on any save when the content has none.
        - ``display_meter_units`` and ``display_meter_water_units`` changes are merged
          into the current units, since SEED would otherwise replace the whole dict.
        - SEED ignores some invalid values without an error, such as an unknown display
          unit, so check ``ignored`` rather than assuming every change was made.
        - Every request goes to the organization the client is set to when the method
          starts, even if ``client.org_id`` changes meanwhile, for example through
          ``get_org_by_name(..., set_org_id=True)`` on another thread.
        - There is no locking: a change another user saves between the read and the
          write is overwritten.

        Args:
            changes (dict): New values keyed by setting name, from
                ``ORGANIZATION_SETTINGS`` or ``ORGANIZATION_WRITE_ONLY_SETTINGS``, such as
                ``{"geocoding_enabled": False, "display_meter_units": {"Natural Gas": "therms"}}``.

        Returns:
            dict: {
                "before": {"geocoding_enabled": True, ...},
                "after": {"geocoding_enabled": False, ...},
                "ignored": []
            }. ``before`` and ``after`` hold only the changed settings. Write-only
            settings cannot be read back, so they are in neither and never in ``ignored``.

        Raises:
            ValueError: If ``changes`` is empty, names an unknown setting, gives a meter
                unit setting that is not a dict, gives a report axis option that is not
                a column ID, or holds a value that cannot be sent as JSON, such as NaN.
            SEEDError: If SEED does not return one of the settings, since saving
                without it would reset it, or if reading, saving, or reading back the
                settings fails. An error while reading says whether the settings were
                saved, and keeps SEED's HTTP status but not its answer. A failed save's
                error has SEED's message and HTTP status but never the request, and has a
                fixed message in place of SEED's answer when that answer could include a
                credential. A request that fails, such as with a ``ConnectionError``, or
                an answer that is not the JSON SEED sends, such as a proxy's sign-in
                page, an empty or 204 answer to the save, or a read that does not return
                this organization with its report axis options and meter units in SEED's
                form, gives a fixed message with the reason and no HTTP status; if that
                happens while saving, the settings may or may not have been saved.
        """
        if not changes:
            raise ValueError("changes must not be empty")
        known = set(ORGANIZATION_SETTINGS) | set(ORGANIZATION_WRITE_ONLY_SETTINGS)
        unknown = sorted(set(changes) - known)
        if unknown:
            raise ValueError(f"Unknown organization settings: {unknown}")
        for key in ORGANIZATION_METER_UNIT_SETTINGS:
            if key in changes and not isinstance(changes[key], dict):
                raise ValueError(f"{key} must be a dict of meter type to unit")
        for key in ORGANIZATION_AXIS_SETTINGS:
            if key in changes:
                _axis_column_ids(changes[key])
        try:
            # requests would fail to send such a value only after the credentials are read.
            json.dumps(changes, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"changes must hold only values that can be sent as JSON: {exc}") from None

        client = _settings_client(self.client)
        current = _get_organization_or_error(client, "Could not read the organization's settings, so none were saved")
        if isinstance(current, SEEDError):
            raise current
        missing = [key for key in ORGANIZATION_SETTINGS if key not in current]
        if missing:
            # ``current`` holds the organization's decrypted credentials.
            del current
            raise SEEDError(f"SEED did not return these organization settings, so saving would reset them: {missing}")

        body = {key: current[key] for key in ORGANIZATION_SETTINGS}
        # GET returns the report axis options as column objects, but save_settings expects column IDs
        for key in ORGANIZATION_AXIS_SETTINGS:
            body[key] = _axis_column_ids(body[key])

        expected: dict[str, Any] = {}
        for key, value in changes.items():
            if key in ORGANIZATION_METER_UNIT_SETTINGS:
                body[key] = {**(current[key] or {}), **value}
            elif key in ORGANIZATION_AXIS_SETTINGS:
                body[key] = _axis_column_ids(value)
            else:
                body[key] = value
            expected[key] = _expected_setting(key, body[key])

        readable = [key for key in changes if key not in ORGANIZATION_WRITE_ONLY_SETTINGS]
        before = {key: current[key] for key in readable}
        failure = _save_settings_or_error(client, body, current)
        # Drop the credentials before anything else can see this frame.
        del body, current
        if failure is not None:
            # ``before`` holds the current credentials that ``changes`` replaces.
            del before
            raise failure

        after = _get_organization_or_error(client, "SEED saved the organization's settings, but they could not be read back")
        if isinstance(after, SEEDError):
            del before
            raise after
        return {
            "before": before,
            "after": {key: after.get(key) for key in readable},
            "ignored": [
                key for key in readable if expected[key] is not _UNCOMPARABLE and _comparable_setting(key, after.get(key)) != expected[key]
            ],
        }

    def get_valid_meter_types_and_units(self) -> dict:
        """Return the meter types SEED knows and the units each one may be displayed in.

        These are the values allowed in the ``display_meter_units`` (``energy``) and
        ``display_meter_water_units`` (``water``) organization settings.

        Returns:
            dict: {
                "energy": {"Electric - Grid": ["kBtu (thousand Btu)", "kWh (thousand Watt-hours)", ...], ...},
                "water": {"Potable Indoor": ["Gallons (US)", "kGal (thousand gallons) (US)", ...], ...}
            }
        """
        return self.client.list(endpoint="valid_meter_types_and_units", data_name="all")

    def get_buildings(self, filters: dict | None = None) -> list[dict]:
        if filters is None:
            filters = {}
        total_qry = self.client.list(endpoint="properties", data_name="pagination", per_page=100)

        # step through each page of the results
        buildings: list[dict] = []
        for i in range(1, total_qry["num_pages"] + 1):
            buildings = buildings + self.client.list(
                endpoint="properties",
                data_name="results",
                per_page=100,
                page=i,
                cycle=self.cycle_id,
                **filters,
            )
        # print(f"number of buildings retrieved: {len(buildings)}")

        return buildings

    @staticmethod
    def _display_column_name(column_name: str) -> str:
        """Return a SEED result column name without its volatile trailing column id."""
        return re.sub(r"_\d+$", "", column_name).strip()

    @classmethod
    def _normalized_column_name(cls, column_name: str) -> str:
        display_name = cls._display_column_name(column_name).casefold()
        display_name = re.sub(r"[^a-z0-9]+", " ", display_name)
        return re.sub(r"\s+", " ", display_name).strip()

    @staticmethod
    def _to_float(value: object) -> float | None:
        if value is None or value == "" or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            number = float(value)
        else:
            try:
                number = float(str(value).replace(",", "").strip())
            except ValueError:
                return None
        return number if math.isfinite(number) else None

    @classmethod
    def resolve_result_column(cls, rows: list[dict], common_names: list[str]) -> dict:
        """Resolve a result column by display/common names.

        SEED API list responses may append the Column id to display names, e.g.
        ``site_eui_90649``. This helper compares names after removing that
        trailing id, so callers do not need to know instance-specific ids.
        """
        normalized_targets = {cls._normalized_column_name(name): name for name in common_names}
        target_terms = [set(target.split()) for target in normalized_targets]
        candidates: list[tuple[str, str]] = []

        for row in rows:
            for column_name in row:
                normalized_column = cls._normalized_column_name(column_name)
                if normalized_column in normalized_targets:
                    candidates.append((normalized_targets[normalized_column], column_name))
                    continue

                column_terms = set(normalized_column.split())
                for terms in target_terms:
                    if terms and terms.issubset(column_terms):
                        candidates.append((cls._display_column_name(column_name), column_name))
                        break

        best_display_name = None
        best_column_name = None
        best_count = 0
        seen: set[str] = set()
        for display_name, column_name in candidates:
            if column_name in seen:
                continue
            seen.add(column_name)
            count = sum(1 for row in rows if cls._to_float(row.get(column_name)) is not None)
            if count > best_count:
                best_display_name = display_name
                best_column_name = column_name
                best_count = count

        if best_column_name is None:
            return {"ok": False, "error": "No populated field matched the provided common_names", "common_names": common_names}

        return {
            "ok": True,
            "display_name": best_display_name,
            "column_name": best_column_name,
            "common_names": common_names,
            "non_null_numeric_count": best_count,
        }

    @classmethod
    def numeric_field_values_from_rows(
        cls,
        rows: list[dict],
        common_names: list[str],
        min_value: float | None = None,
        max_value: float | None = None,
    ) -> dict:
        resolved = cls.resolve_result_column(rows, common_names)
        if not resolved.get("ok"):
            return {**resolved, "property_count": len(rows)}

        column_name = resolved["column_name"]
        all_values = [value for row in rows if (value := cls._to_float(row.get(column_name))) is not None]
        values = [value for value in all_values if (min_value is None or value >= min_value) and (max_value is None or value <= max_value)]
        sorted_values = sorted(values)
        summary = None
        if sorted_values:
            summary = {
                "count": len(sorted_values),
                "min": min(sorted_values),
                "p25": cls._percentile(sorted_values, 0.25),
                "median": cls._percentile(sorted_values, 0.5),
                "p75": cls._percentile(sorted_values, 0.75),
                "mean": sum(sorted_values) / len(sorted_values),
                "max": max(sorted_values),
            }

        return {
            "ok": True,
            "property_count": len(rows),
            "resolved_field": resolved,
            "all_value_count": len(all_values),
            "null_or_non_numeric_count": len(rows) - len(all_values),
            "range": {"min": min_value, "max": max_value},
            "below_range_count": sum(1 for value in all_values if min_value is not None and value < min_value),
            "above_range_count": sum(1 for value in all_values if max_value is not None and value > max_value),
            "value_count": len(values),
            "values": values,
            "summary": summary,
        }

    @staticmethod
    def _percentile(sorted_values: list[float], pct: float) -> float:
        index = (len(sorted_values) - 1) * pct
        low_index = math.floor(index)
        high_index = math.ceil(index)
        if low_index == high_index:
            return sorted_values[low_index]
        return sorted_values[low_index] * (high_index - index) + sorted_values[high_index] * (index - low_index)

    @staticmethod
    def _build_fixed_range_histogram(values: list[float], min_value: float, max_value: float, bins: int) -> list[dict]:
        if bins <= 0:
            raise ValueError("bins must be greater than 0")
        if max_value <= min_value:
            raise ValueError("max_value must be greater than min_value")

        bin_width = (max_value - min_value) / bins
        histogram = [
            {
                "min": min_value + index * bin_width,
                "max": min_value + (index + 1) * bin_width,
                "count": 0,
            }
            for index in range(bins)
        ]

        for value in values:
            if value < min_value or value > max_value:
                continue
            index = min(bins - 1, int((value - min_value) / bin_width))
            histogram[index]["count"] += 1

        return histogram

    def get_properties_by_criteria(self, criteria: dict | None = None, limit: int | None = None) -> list[dict]:
        criteria = dict(criteria or {})
        per_page = 100
        pagination = self.client.list(endpoint="properties", data_name="pagination", per_page=per_page, **criteria)
        num_pages = int(pagination.get("num_pages", 1))
        properties: list[dict] = []

        for page in range(1, num_pages + 1):
            page_results = self.client.list(
                endpoint="properties",
                data_name="results",
                per_page=per_page,
                page=page,
                **criteria,
            )
            for row in page_results:
                properties.append(row)
                if limit is not None and len(properties) >= limit:
                    return properties

        return properties

    def get_property_field_values_by_cycle(
        self,
        common_names: list[str] | None = None,
        cycle_id: int | None = None,
        cycle_name: str | None = None,
        criteria: dict | None = None,
        min_value: float | None = None,
        max_value: float | None = None,
        max_records: int = 10000,
    ) -> dict:
        common_names = common_names or SITE_EUI_COMMON_NAMES
        if cycle_id is None and cycle_name:
            cycle = self.get_cycle_by_name(cycle_name)
            cycle_id = cycle["id"]
        elif cycle_id is None:
            cycle_id = self.cycle_id

        criteria = dict(criteria or {})
        criteria["cycle"] = int(cycle_id)
        properties = self.get_properties_by_criteria(criteria=criteria, limit=max_records + 1)
        if len(properties) > max_records:
            return {
                "ok": False,
                "error": f"Matched more than max_records={max_records} properties",
                "criteria": criteria,
            }

        result = self.numeric_field_values_from_rows(
            properties,
            common_names=common_names,
            min_value=min_value,
            max_value=max_value,
        )
        return {
            **result,
            "criteria": criteria,
            "cycle_id": cycle_id,
        }

    def get_property_field_histogram_by_cycle(
        self,
        common_names: list[str] | None = None,
        cycle_id: int | None = None,
        cycle_name: str | None = None,
        criteria: dict | None = None,
        min_value: float = -50,
        max_value: float = 100,
        bins: int = 15,
        max_records: int = 10000,
    ) -> dict:
        values_result = self.get_property_field_values_by_cycle(
            common_names=common_names,
            cycle_id=cycle_id,
            cycle_name=cycle_name,
            criteria=criteria,
            min_value=min_value,
            max_value=max_value,
            max_records=max_records,
        )
        if not values_result.get("ok"):
            return values_result

        try:
            histogram = self._build_fixed_range_histogram(
                values=values_result["values"],
                min_value=float(min_value),
                max_value=float(max_value),
                bins=bins,
            )
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        return {
            **{key: value for key, value in values_result.items() if key != "values"},
            "bins": histogram,
            "bin_count": bins,
            "bin_width": (max_value - min_value) / bins,
        }

    @classmethod
    def _column_match_score(cls, column: dict, search_names: list[str]) -> tuple[int, list[str]]:
        searchable_values = [
            str(column.get("column_name", "")),
            str(column.get("display_name", "")),
        ]
        normalized_values = [cls._normalized_column_name(value) for value in searchable_values if value]
        best_score = 0
        matched_names: list[str] = []

        for search_name in search_names:
            normalized_search = cls._normalized_column_name(search_name)
            if not normalized_search:
                continue

            search_terms = set(normalized_search.split())
            score = 0
            for normalized_value in normalized_values:
                value_terms = set(normalized_value.split())
                if normalized_search == normalized_value:
                    score = max(score, 100)
                elif normalized_search in normalized_value:
                    score = max(score, 80)
                elif search_terms and search_terms.issubset(value_terms):
                    score = max(score, 70)
                elif value_terms and value_terms.issubset(search_terms):
                    score = max(score, 60)

            if score > 0:
                matched_names.append(search_name)
                best_score = max(best_score, score)

        return best_score, matched_names

    @staticmethod
    def _with_populated_fraction(column: dict, total_records: int | None) -> dict:
        count = int(column.get("count") or 0)
        result = {**column, "count": count}
        result["populated_fraction"] = count / total_records if total_records else None
        return result

    @classmethod
    def find_matching_columns_from_stats(
        cls,
        stats_result: dict,
        search_names: list[str],
        limit: int = 20,
        include_empty: bool = True,
        top_populated_limit: int = 10,
    ) -> dict:
        """Find matching property columns in an analysis stats response.

        Matches are ranked by populated count first so duplicate or similarly
        named SEED columns surface with the version that contains the most data.
        """
        search_names = [name.strip() for name in search_names if name and name.strip()]
        if not search_names:
            return {"ok": False, "error": "search_names is required"}
        if limit <= 0:
            return {"ok": False, "error": "limit must be greater than 0"}
        if top_populated_limit <= 0:
            return {"ok": False, "error": "top_populated_limit must be greater than 0"}

        total_records = stats_result.get("total_records")
        stats = stats_result.get("stats", [])
        enriched_stats = [cls._with_populated_fraction(column, total_records) for column in stats]
        populated_columns = sorted(
            [column for column in enriched_stats if column["count"] > 0],
            key=lambda column: (-column["count"], str(column.get("display_name") or column.get("column_name") or "")),
        )

        matches: list[dict[str, Any]] = []
        for column in enriched_stats:
            score, matched_names = cls._column_match_score(column, search_names)
            if score == 0:
                continue
            if not include_empty and column["count"] == 0:
                continue
            matches.append(
                {
                    **column,
                    "match_score": score,
                    "matched_names": matched_names,
                },
            )

        matches.sort(
            key=lambda column: (
                -column["count"],
                -column["match_score"],
                str(column.get("display_name") or column.get("column_name") or ""),
            ),
        )

        return {
            "ok": True,
            "search_names": search_names,
            "total_records": total_records,
            "count": min(len(matches), limit),
            "total_match_count": len(matches),
            "columns": matches[:limit],
            "top_populated_columns": populated_columns[:top_populated_limit],
        }

    def get_property_column_summary_by_cycle(
        self,
        cycle_id: int | None = None,
        cycle_name: str | None = None,
        column_names: list[str] | None = None,
        include_raw_data: bool = False,
        raw_data_limit: int = 100,
    ) -> dict:
        """Return property column summary data for a cycle.

        Uses the v4 ``properties/column_summary`` endpoint, which requires a SEED version
        newer than 3.4.0 (SEED-platform/seed#5262). Calling this against an older or
        exactly-3.4.0 SEED instance raises ``SEEDVersionError``.

        Note: the SEED endpoint reads ``cycle_ids``/``column_names`` as comma-separated
        query string values (not repeated/list-style params), and requires
        ``column_names`` to be set (use ``"all"`` to summarize every column). This method
        passes ``column_names="all"`` by default when none are given.
        """
        self._require_min_seed_version(
            MIN_SEED_VERSION_FOR_COLUMN_SUMMARY,
            feature="get_property_column_summary_by_cycle",
            reference="https://github.com/SEED-platform/seed/pull/5262",
            inclusive=False,
        )

        if cycle_id is None and cycle_name:
            cycle = self.get_cycle_by_name(cycle_name)
            cycle_id = cycle["id"]
        elif cycle_id is None:
            cycle_id = self.cycle_id

        cleaned_column_names = [str(name).strip() for name in (column_names or []) if name and str(name).strip()]
        payload: dict[str, Any] = {
            "cycle_ids": str(int(cycle_id)),
            "column_names": ",".join(cleaned_column_names) if cleaned_column_names else "all",
            "include_raw_data": bool(include_raw_data),
            "raw_data_limit": int(raw_data_limit),
        }
        return self.client.list(endpoint="properties_column_summary", data_name="all", **payload)

    def get_property_column_stats_by_cycle(
        self,
        cycle_id: int | None = None,
        cycle_name: str | None = None,
    ) -> dict:
        """Backward-compatible wrapper for property column summary data.

        Requires a SEED version newer than 3.4.0 (SEED-platform/seed#5262); raises
        ``SEEDVersionError`` otherwise, via ``get_property_column_summary_by_cycle``.
        """
        return self.get_property_column_summary_by_cycle(cycle_id=cycle_id, cycle_name=cycle_name)

    def find_property_columns_by_name(
        self,
        search_names: list[str],
        cycle_id: int | None = None,
        cycle_name: str | None = None,
        limit: int = 20,
        include_empty: bool = True,
        top_populated_limit: int = 10,
    ) -> dict:
        """Find property columns by display/common name and include populated-count stats.

        Requires a SEED version newer than 3.4.0 (SEED-platform/seed#5262); raises
        ``SEEDVersionError`` otherwise, via ``get_property_column_summary_by_cycle``.
        """
        if cycle_id is None and cycle_name:
            cycle = self.get_cycle_by_name(cycle_name)
            cycle_id = cycle["id"]
        elif cycle_id is None:
            cycle_id = self.cycle_id

        stats_result = self.get_property_column_summary_by_cycle(cycle_id=cycle_id, cycle_name=cycle_name)
        result = self.find_matching_columns_from_stats(
            stats_result=stats_result,
            search_names=search_names,
            limit=limit,
            include_empty=include_empty,
            top_populated_limit=top_populated_limit,
        )
        if result.get("ok"):
            result["cycle_id"] = int(cycle_id)
        return result

    def get_property_view(self, property_view_id: int) -> dict:
        """Return a single property (view and state) by the property view id. It is
        recommended to use the more verbose version of `get_property` below.

        Args:
            property_view_id (int): ID of the property to return. This is the ID that is in the URL http://SEED_URL/app/#/properties/{property_view_id} and resolves to {host}/api/v3/property_views/{property_view_id}

        Returns:
            dict: {
                'id': property_view_id,
                'state': {
                    'extra_data': {},
                },
                'measures': [],
                ...
            }
        """
        return self.client.get(property_view_id, endpoint="property_views", data_name="property_views")

    def get_property(self, property_view_id: int) -> dict:
        """Return a single property by the property view id.

        Args:
            property_view_id (int): ID of the property view with a property to return. This is the ID that is in the URL http://SEED_URL/app/#/properties/{property_view_id}

        Returns:
            dict: {
                'state': {
                    'extra_data': {},
                },
                'cycle': {...},
                'property': {...},
                'labels': {...},
                'measures': {...}
                ...
            }
        """
        # NOTE: this seems to be the call that OEP uses (returns property and labels dictionaries)
        return self.client.get(property_view_id, endpoint="properties", data_name="properties")

    def get_site_eui_benchmark_data(
        self, dataset: str = "category", output_format: str = "json", year_reported: int | None = None
    ) -> dict | str:
        """Return ENERGY STAR site EUI benchmark data.

        Uses the ``benchmark_data/site_eui`` endpoint proposed in
        SEED-platform/seed#5270, which is not yet merged as of writing. This feature
        will only be available in a SEED release *after* 3.4.0 (exact version TBD);
        calling this against an older/current SEED instance raises ``SEEDVersionError``.

        Args:
            dataset (str): ``category`` or ``subcategory`` benchmark dataset.
            output_format (str): ``json`` or ``csv``.
            year_reported (int, optional): the year the buildings reported, such as 2023. Defaults to
                the most recent year SEED has. The JSON payload lists every year in ``available_years``,
                and SEED refuses a year it does not have.

        Returns:
            dict | str: JSON response payload for ``json`` format, or CSV string for ``csv`` format.

        Raises:
            SEEDVersionError: if SEED answers with another year than ``year_reported``, as a SEED from
                before it had more than one year does.
        """
        if dataset not in {"category", "subcategory"}:
            raise ValueError("dataset must be either 'category' or 'subcategory'")
        if output_format not in {"json", "csv"}:
            raise ValueError("output_format must be either 'json' or 'csv'")

        self._require_min_seed_version(
            MIN_SEED_VERSION_FOR_BENCHMARK_DATA,
            feature="get_site_eui_benchmark_data",
            reference="https://github.com/SEED-platform/seed/pull/5270",
            inclusive=False,
        )

        request_params: dict[str, Any] = {
            "endpoint": "benchmark_data_site_eui",
            "data_name": "all",
            "dataset": dataset,
        }
        if output_format != "json":
            request_params["output_format"] = output_format
        if year_reported is not None:
            request_params["year_reported"] = year_reported

        result = self.client.list(**request_params)
        if output_format == "csv" and isinstance(result, dict):
            content = result.get("content")
            if isinstance(content, (bytes, bytearray)):
                result = content.decode("utf-8")

        if year_reported is not None:
            # A SEED without this parameter ignores it and sends the only year it has.
            rows = result.get("data") if isinstance(result, dict) else DictReader(io.StringIO(result))
            first_row = next(iter(rows or []), None)
            if first_row is not None and str(first_row.get("year_reported")) != str(year_reported):
                raise SEEDVersionError(
                    feature="get_site_eui_benchmark_data(year_reported=...)",
                    required_version="that has the benchmark data of more than one year",
                    current_version=".".join(str(part) for part in self._connected_seed_version()),
                )
        return result

    def get_site_eui_benchmark_data_as_json(self, dataset: str = "category", year_reported: int | None = None) -> dict:
        """Return ENERGY STAR site EUI benchmark data as JSON.

        Requires a SEED version newer than 3.4.0 (SEED-platform/seed#5270, not yet
        merged as of writing); raises ``SEEDVersionError`` otherwise, via
        ``get_site_eui_benchmark_data``. ``year_reported`` defaults to the most recent
        year SEED has.
        """
        result = self.get_site_eui_benchmark_data(dataset=dataset, year_reported=year_reported)
        if isinstance(result, dict):
            return result
        raise ValueError("Expected JSON response from benchmark data endpoint")

    def get_properties_by_cycles(self, column_list_profile_id: int, cycle_ids: list[int]) -> list:
        """_summary_

        Args:
            column_list_profile_id (int): ID of the column list profile to use, which defines the columns to return
            cycle_ids (list[int]): list of the cycle IDs to filter on

        Returns:
            list: list of dictionaries of each property, grouped by primary key (matching criteria)
        """
        # coerce IDs into integers
        column_list_profile_id = int(column_list_profile_id)
        cycle_ids = [int(cycle_id) for cycle_id in cycle_ids]

        payload = {"profile_id": column_list_profile_id, "cycle_ids": cycle_ids}
        return self.client.post(endpoint="properties_filter_by_cycle", json=payload)

    def filter_properties(
        self,
        cycle_id: int,
        filters: dict[str, Any] | None = None,
        shown_column_ids: list[int] | None = None,
        include_related: bool = False,
        page: int = 1,
        per_page: int = 100,
    ) -> dict:
        """Return one page of the properties in a cycle, filtered by column values.

        Wraps SEED's ``properties/filter`` endpoint, the one behind the inventory list
        page. Each filter key is a column's ``name`` as SEED reports it,
        ``{column_name}_{column_id}`` (for example ``custom_id_1_12``), optionally
        followed by a lookup: ``__exact``, ``__icontains``, ``__lt``, ``__lte``,
        ``__gt``, ``__gte``, ``__isnull`` or ``__ne``. Filters are combined with AND.

        Two SEED behaviors to keep in mind:

        - A key that names no column is ignored, so a misspelled key returns every
          property in the cycle instead of an error.
        - Each value is split on commas and every part must match, so a value that
          contains a comma cannot be matched exactly.

        Args:
            cycle_id (int): cycle to list. Required, since SEED otherwise uses the
                organization's first cycle by name.
            filters (dict, optional): column filters, as described above.
            shown_column_ids (list[int], optional): IDs of the columns to return in
                each result. Defaults to SEED's choice, every column that is not
                extra data.
            include_related (bool, optional): also return each property's tax lots and
                apply filters on tax lot columns. Defaults to False.
            page (int, optional): page number, starting at 1. Defaults to 1.
            per_page (int, optional): results per page. Defaults to 100.

        Returns:
            dict: {
                "pagination": {"page": 1, "num_pages": 1, "total": 1, ...},
                "cycle_id": 2,
                "results": [
                    {
                        "id": 15,  # the property ID
                        "property_view_id": 21,
                        "property_state_id": 33,
                        "custom_id_1_12": "RPUID-1",  # one key per shown column
                        ...
                    }
                ]
            }
        """
        if page < 1:
            raise ValueError("page must be 1 or greater")
        if per_page < 1:
            raise ValueError("per_page must be 1 or greater")

        params: dict[str, Any] = {
            **(filters or {}),
            "cycle": int(cycle_id),
            "page": page,
            "per_page": per_page,
            "include_related": "true" if include_related else "false",
        }
        if shown_column_ids:
            params["shown_column_ids"] = ",".join(str(int(column_id)) for column_id in shown_column_ids)

        # The body must not be empty: py-seed sends the query parameters as the body
        # when it is. A null profile_id is what SEED assumes when none is given.
        return self.client.post(endpoint="properties_filter", data_name="all", json={"profile_id": None}, **params)

    def get_column_list_profiles(self, inventory_type: str | None = None, profile_location: str | None = None) -> dict:
        """Return the list of column list profiles that are available for the organization

        Args:
            inventory_type (str, optional): Property or Tax Lot. Defaults to "Property".
            profile_location (str, optional): Detail View Profile or List View Profile. Defaults to "List View Profile".

        Returns:
            dict: {
                "status": "success",
                "data": [
                    {
                    "id": 2,
                    "name": "test",
                    "profile_location": "List View Profile",
                    "inventory_type": "Property",
                    "columns": [
                        {
                        "id": 1367,
                        "pinned": true,
                        "order": 2,
                        "column_name": "pm_property_id",
                        "table_name": "PropertyState",
                        }, ..
                    ]
                    },
                    ...
        """
        payload = {}
        if inventory_type:
            payload["inventory_type"] = inventory_type
        if profile_location:
            payload["profile_location"] = profile_location

        # do a check on the strings for inventory type and profile location, only if not none
        if inventory_type and inventory_type not in ["Property", "Tax Lot"]:
            raise ValueError("inventory_type must be either 'Property' or 'Tax Lot'")
        if profile_location and profile_location not in ["List View Profile", "Detail View Profile"]:
            raise ValueError("profile_location must be either 'List View Profile' or 'Detail View Profile")

        # column_list_profiles/?brief=false&inventory_type=Property&organization_id=7&profile_location=List+View+Profile
        return self.client.list(endpoint="column_list_profiles", **payload)

    def get_or_create_column_list_profile(
        self,
        name: str,
        inventory_type: str = "Property",
        profile_location: str = "List View Profile",
        columns: list | None = None,
    ) -> dict:
        """Create a column list profile with the given name and columns. This method will check if the name already exists, and if it does, will
        return the existing column list profile. If creating a new one, then if the columns are empty, then a default set of columns will be used only.

        Args:
            name (str): Name of the column list profile to create
            inventory_type (str, optional): Property or Tax Lot. Defaults to "Property".
            profile_location (str, optional): Detail View Profile or List View Profile. Defaults to "List View Profile".
            columns (dict, optional): dictionary of columns in the format below. Defaults to {}.


        Returns: Either an existing or newly created column list profile
            dict: {
                'id': 2,
                'name': 'test',
                'profile_location': 'List View Profile',
                'inventory_type': 'Property',
                'columns': [
                    {
                    'id': 1367,
                    'pinned': True,
                    'order': 2,
                    'column_name': 'pm_property_id',
                    'table_name': 'PropertyState',
                    }, ..
                ]
            }

        """
        # get the list of all column list profiles of inventory type and profile location
        column_list_profiles = self.get_column_list_profiles(inventory_type=inventory_type, profile_location=profile_location)
        if column_list_profiles != []:
            for profile in column_list_profiles:
                if profile["name"] == name:
                    return profile

        # if here, then we will need to create a new column list profile
        payload: dict[str, Any] = {}
        payload["name"] = name
        payload["inventory_type"] = inventory_type
        payload["profile_location"] = profile_location
        if columns is None:
            columns = []
        if columns == []:
            # get the default columns
            seed_columns = self.get_columns()
            # grab only the columns that are on the PropertyState and named pm_property_id, address_line_1, and on the TaxLotState named jurisdiction_tax_lot_id
            column_list: list[dict] = []
            for add_column in seed_columns["columns"]:
                # This should be extended as needed. Not sure how to find the best default columns, other than just running the 'trigger_show_only_populated' method
                if add_column["table_name"] == "PropertyState" and add_column["column_name"] in ["pm_property_id", "address_line_1"]:
                    # only add "id", "column_name", "order", "pinned", "table_name"
                    to_add_column = {k: add_column[k] for k in ["id", "table_name", "column_name"]}
                    to_add_column["pinned"] = False
                    to_add_column["order"] = len(column_list) + 1
                    column_list.append(to_add_column)
                elif add_column["table_name"] == "TaxLotState" and add_column["column_name"] == "jurisdiction_tax_lot_id":
                    to_add_column = {k: add_column[k] for k in ["id", "table_name", "column_name"]}
                    to_add_column["pinned"] = False
                    to_add_column["order"] = len(column_list) + 1
                    column_list.append(to_add_column)

            payload["columns"] = column_list
        else:
            payload["columns"] = columns
        payload["derived_columns"] = []

        return self.client.post(endpoint="column_list_profiles", json=payload)

    def trigger_show_only_populated(
        self,
        cycle_id: int,
        column_list_profile_name: str,
        inventory_type: str = "Property",
        profile_location: str = "List View Profile",
    ) -> dict:
        """Trigger the only show populated columns for the given cycle and column list profile name. If the column list profile name does not exist, then it will create a new one.

        Args:
            cycle_id (int): ID of the cycle to run the show only populated on
            name (str): Name of the column list profile to create
            inventory_type (str, optional): Property or Tax Lot. Defaults to "Property".
            profile_location (str, optional): Detail View Profile or List View Profile. Defaults to "List View Profile".

        Returns:
            dict: dict of the updated column list profile
        """
        # get the ID of the column_list_profile_name
        column_list_profiles = self.get_column_list_profiles()
        column_list_profile_id = None
        for profile in column_list_profiles:
            if profile["name"] == column_list_profile_name:
                column_list_profile_id = profile["id"]
                break

        if not column_list_profile_id:
            # create a default column list profile
            column_list_profile = self.get_or_create_column_list_profile(column_list_profile_name, inventory_type, profile_location)
            column_list_profile_id = column_list_profile["id"]

        if not column_list_profile_id:
            raise ValueError(f"Could not find column list profile with name {column_list_profile_name} to run show only populated")

        # SEED treats any inventory type other than "Property" as "Tax Lot"
        return self.show_populated_columns(column_list_profile_id, cycle_id, "Property" if inventory_type == "Property" else "Tax Lot")

    def get_column_list_profile(self, column_list_profile_id: int) -> dict:
        """Return one column list profile by its ID.

        Args:
            column_list_profile_id (int): ID of the column list profile.

        Returns:
            dict: {
                "id": 3,
                "name": "Populated",
                "profile_location": "List View Profile",
                "inventory_type": "Property",
                "columns": [{"id": 12, "column_name": "custom_id_1", "table_name": "PropertyState", "order": 1, "pinned": False}, ...],
                "derived_columns": []
            }
        """
        return self.client.get(int(column_list_profile_id), endpoint="column_list_profiles", data_name="data")

    def show_populated_columns(self, column_list_profile_id: int, cycle_id: int, inventory_type: str = "Property") -> dict:
        """Replace a column list profile's columns with the columns that have data in a cycle.

        Wraps SEED's ``PUT /api/v3/column_list_profiles/{id}/show_populated/``. SEED changes
        the profile in place and keeps no copy of its previous columns, so read it first
        with ``get_column_list_profile`` if it may need restoring. A column counts as
        populated when any record in the cycle has a value for it. The profile ends up
        with every populated column of the ``inventory_type``'s table, so columns can be
        added as well as removed, and columns of the other table are dropped. SEED does
        not check that the cycle is in the organization or has any records: either way
        the profile is left with no columns at all.

        Args:
            column_list_profile_id (int): ID of the column list profile to change.
            cycle_id (int): ID of the cycle whose records decide which columns are kept.
            inventory_type (str, optional): ``Property`` or ``Tax Lot``, which should match
                the profile. SEED treats any other value as ``Tax Lot``. Defaults to
                ``Property``.

        Returns:
            dict: the updated column list profile, shaped like ``get_column_list_profile``.

        Raises:
            ValueError: If ``inventory_type`` is not ``Property`` or ``Tax Lot``.
        """
        if inventory_type not in {"Property", "Tax Lot"}:
            raise ValueError('inventory_type must be "Property" or "Tax Lot"')

        return self.client.put(
            None,
            required_pk=False,
            endpoint="column_list_profiles_pk_show_populated",
            data_name="data",
            json={"cycle_id": int(cycle_id), "inventory_type": inventory_type},
            url_args={"PK": int(column_list_profile_id)},
        )

    def search_buildings(
        self,
        identifier_filter: str | None = None,
        identifier_exact: str | None = None,
        cycle_id: int | None = None,
    ) -> dict:
        # TODO: create an alias to also have this be search_properties
        if not cycle_id:
            cycle_id = self.cycle_id
        payload: dict[str, Any] = {
            "cycle": cycle_id,
        }
        if identifier_filter is not None:
            payload["identifier"] = identifier_filter

        if identifier_exact is not None:
            payload["identifier_exact"] = identifier_exact

        properties = self.client.get(None, required_pk=False, endpoint="properties_search", **payload)
        return properties

    def get_labels(self, filter_by_name: list | None = None) -> list:
        """Get a list of all the labels in the organization. Filter by name if desired.

        Args:
            filter_by_name (list, optional): list of subset of labels to return. Defaults to None.

        Returns:
            list: [
                {
                    'id': 8,
                    'name': 'Call',
                    'color': 'blue',
                    'organization_id': 1,
                    'show_in_list': False
                }, {
                    'id': 14,
                    'name': 'Change of Ownership',
                    'color': 'blue',
                    'organization_id': 1,
                    'show_in_list': False
                }, ...
            ]
        """
        labels = self.client.list(endpoint="labels")
        if filter_by_name is not None:
            labels = [label for label in labels if label["name"] in filter_by_name]
        return labels

    def get_or_create_label(self, label_name: str, color: str = "blue", show_in_list: bool = False) -> dict:
        """_summary_

        Args:
            label_name (str): Name of label. SEED enforces uniqueness of label names within an organization.
            color (str, optional): Default color of the label. Must be from red, blue, light blue, green, white, orange, gray. 'blue' is the default.
            show_in_list (bool, optional): If true, then the label is shown in the inventory list page as part of the column. Defaults to False.

        Returns:
            dict: {
                'id': 87,
                'name': 'label name',
                'color': 'green',
                'organization_id': 1,
                'show_in_list': true
            }
        """
        # First check if the label exists
        label = self.get_labels(filter_by_name=[label_name])
        if len(label) == 1:
            return label[0]

        payload = {"name": label_name, "color": color, "show_in_list": show_in_list}
        return self.client.post(endpoint="labels", json=payload)

    def update_label(
        self,
        label_name: str,
        new_label_name: str | None = None,
        new_color: str | None = None,
        new_show_in_list: bool | None = None,
    ) -> dict:
        """Update an existing label with the new_* fields. If the new_* fields are not provided, then the existing values are used.

        Args:
            label_name (str): Name of existing label. This is required and must match an existing label name for the organization
            new_label_name (str, optional): New name of the label. Defaults to None.
            new_color (str, optional): New color of the label. Must be from red, blue, light blue, green, white, orange, gray. Defaults to None
            new_show_in_list (bool, optional): New boolean on whether to show the label in the inventory list page. Defaults to None.

        Raises:
            ValueError: If the label does not exist.

        Returns:
            dict: {
                'id': 87,
                'name': 'label name',
                'color': 'green',
                'organization_id': 1,
                'show_in_list': true
            }
        """
        # color (str, optional): Default color of the label. Must be from red, blue, light blue, green, white, orange, gray. 'blue' is the default.
        # get the existing label
        label = self.get_labels(filter_by_name=[label_name])
        if len(label) != 1:
            raise ValueError(f"Could not find label to update of {label_name}")
        current_label = label[0]

        if new_label_name is not None:
            current_label["name"] = new_label_name

        if new_color is not None:
            current_label["color"] = new_color

        if new_show_in_list is not None:
            current_label["show_in_list"] = new_show_in_list

        # remove the org id from the json data
        current_label.pop("organization_id")

        return self.client.put(current_label["id"], endpoint="labels", json=current_label)

    def delete_label(self, label_name: str) -> dict:
        """Deletes an existing label. This method will look up the ID of the label to delete.

        Args:
            label_name (str): Name of the label to delete.

        Returns:
            dict: info on the deleted label
        """
        label = self.get_labels(filter_by_name=[label_name])
        if len(label) != 1:
            raise ValueError(f"Could not find label to delete with name {label_name}")
        label_id = label[0]["id"]

        return self.client.delete(label_id, endpoint="labels")

    def get_view_ids_with_label(self, label_names: str | list | None = None) -> list:
        """Get the view IDs of the properties with a given label name(s). Can be a single
        label or a list of labels.

        Note that with labels, the data.selected field is for property view ids! SEED was updated
        in June 2022 to add in the label_names to filter on.

        Args:
            label_names (str, list, optional): list of the labels to filter on. Defaults to [].

        Returns:
            list: list of labels and the views they are associated with
        """
        if label_names is None:
            label_names = []
        # if the label_names is not a list, then make it one
        if not isinstance(label_names, list):
            label_names = [label_names]

        properties = self.client.post(
            endpoint="properties_labels",
            cycle=self.cycle_id,
            json={"label_names": label_names},
        )
        return properties

    def update_labels_of_buildings(
        self,
        add_label_names: list,
        remove_label_names: list,
        building_ids: list,
        inventory_type: str = "property",
    ) -> dict:
        """Add label names to the passed building ids.

        Args:
            add_label_names (list): list of label names to add, will be converted to IDs
            remove_label_names (list): list of label names to remove, will be converted to IDs
            building_ids (list): list of building IDs (property_view_id) to add/remove labels
            inventory_type (str, optional): taxlot or property inventory. Defaults to 'property'.

        Raises:
            ValueError: if you don't pass the inventory type correction it will error out

        Returns:
            dict: {
                'status': 'success',
                'num_updated': 3,
                'labels': [
                    {'id': 3, 'color': 'blue', 'name': 'Violation'}
                    {'id': 16, 'color': 'green', 'name': 'Complied'}
                ]
            }
        """
        if inventory_type == "property":
            endpoint = "labels_property"
        elif inventory_type == "tax_lot":
            endpoint = "labels_taxlot"
        else:
            raise ValueError("inventory_type must be either property or tax_lot")

        # first make sure that the labels exist
        labels = self.client.list(endpoint="labels")
        # create a label id look up
        label_id_lookup = {label["name"]: label["id"] for label in labels}

        # now find the IDs of the labels that we want to add and remove
        add_label_ids = []
        remove_label_ids = []
        for label_name in add_label_names:
            if label_name in label_id_lookup:
                add_label_ids.append(label_id_lookup[label_name])
            else:
                logger.warning(f"label name {label_name} not found in SEED, skipping")

        for label_name in remove_label_names:
            if label_name in label_id_lookup:
                remove_label_ids.append(label_id_lookup[label_name])
            else:
                logger.warning(f"label name {label_name} not found in SEED, skipping")

        payload = {
            "inventory_ids": building_ids,
            "add_label_ids": add_label_ids,
            "remove_label_ids": remove_label_ids,
        }
        result = self.client.put(None, required_pk=False, endpoint=endpoint, json=payload)
        return result

    def create_building(self, params: dict) -> dict:
        """
        Creates a building with unique ID (either pm_property_id or custom_id_1 for now)
        Expects params to contain a state dictionary and a cycle id
        Optionally pass in a cycle ID

        Returns the created property_view id
        """
        # first try matching on custom_id_1
        matching_id = params.get("state", {}).get("custom_id_1", None)

        if not matching_id:
            # then try on pm_property_id
            matching_id = params.get("state", {}).get("pm_property_id", None)

            if not matching_id:
                raise ValueError("This property does not have a pm_property_id or a custom_id_1 for matching...cannot create.")

        cycle_id = params.get("cycle_id")
        # include appropriate cycle in search (if not using the default cycle set on the class)
        buildings = self.search_buildings(identifier_exact=matching_id, cycle_id=cycle_id)

        if len(buildings) > 0:
            raise ValueError("A property matching the provided matching ID (pm_property_id or custom_id_1) already exists.")

        results = self.client.post(endpoint="properties", json=params)
        return results

    def update_building(self, property_view_id, params: dict) -> dict:
        """
        Updates a building's property_view
        Expects property_view_id and params to contain a state dictionary
        """
        results = self.client.put(property_view_id, endpoint="properties", json=params)
        return results

    def get_cycles(self) -> list:
        """Return a list of all the cycles for the organization.

        Returns:
            list: [
                {
                    'name': '2021 Calendar Year',
                    'start': '2020-12-31T23:53:00-08:00',
                    'end': '2021-12-31T23:53:00-08:00',
                    'organization': 1,
                    'user': None,
                    'id': 2
                },
                {
                    'name': '2023',
                    'start': '2023-01-01T00:00:00-08:00',
                    'end': '2023-12-31T00:00:00-08:00',
                    'organization': 1,
                    'user': 1,
                    'id': 3
                }
                ...
            ]
        """
        # first list the cycles
        return self.client.list(endpoint="cycles", data_name="cycles")

    def create_cycle(self, cycle_name: str, start_date: date, end_date: date) -> dict:
        """Name of the cycle to create. If the cycle already exists, then it will
        create a new one. This is the default behavior of SEED.

        Args:
            cycle_name (str): Name of the cycle
            start_date (date): MM/DD/YYYY of start date cycle
            end_date (date): MM/DD/YYYY of end data for cycle

        Returns:
            dict: {
                    'name': 'new cycle 351cd7e1',
                    'start': '2021-01-01T00:00:00-08:00',
                    'end': '2022-01-01T00:00:00-08:00',
                    'organization': 1,
                    'user': 1,
                    'id': 24
                }
        """
        post_data = {
            "name": cycle_name,
            "start": start_date.strftime("%Y-%m-%d"),
            "end": end_date.strftime("%Y-%m-%d"),
        }

        # before creating, check if the name already exists. SEED allows the same name of cycles,
        # but we really shouldn't
        existing_cycles = self.get_cycles()
        for cycle in existing_cycles:
            if cycle["name"] == cycle_name:
                raise ValueError(f"A cycle with this name already exists: '{cycle_name}'")

        return self.client.post(endpoint="cycles", data_name="cycles", json=post_data)

    def update_cycle(self, cycle_id: int, cycle_name: str, start_date: date, end_date: date) -> dict:
        """Rename a cycle or change its dates.

        Wraps SEED's ``PUT /api/v3/cycles/{id}/``. SEED has no partial update for cycles,
        so the name and both dates are always sent; pass the current values for any that
        should stay the same. SEED does not check that the start is before the end, that
        the name is unique, or that the cycle is empty, and it does not move inventory
        that is already in the cycle.

        Args:
            cycle_id (int): ID of the cycle to update.
            cycle_name (str): New (or current) name of the cycle.
            start_date (date): New (or current) start date.
            end_date (date): New (or current) end date.

        Returns:
            dict: {
                'name': '2021 Calendar Year',
                'start': '2021-01-01',
                'end': '2022-01-01',
                'organization': 1,
                'user': None,
                'id': 2
            }

        Raises:
            ValueError: If the name is blank.
        """
        if not str(cycle_name).strip():
            raise ValueError("cycle_name must not be blank")

        put_data = {
            "name": cycle_name,
            "start": start_date.strftime("%Y-%m-%d"),
            "end": end_date.strftime("%Y-%m-%d"),
        }
        return self.client.put(int(cycle_id), endpoint="cycles", data_name="cycles", json=put_data)

    def get_or_create_cycle(
        self,
        cycle_name: str,
        start_date: date,
        end_date: date,
        set_cycle_id: bool = False,
    ) -> dict:
        """Get or create a new cycle. If the cycle_name already exists, then it simply returns
        the existing cycle. However, if the cycle_name does not exist, then it will create a new cycle.

        Args:
            cycle_name (str): name of the cycle to get or create
            start_date (date): MM/DD/YYYY of start date cycle
            end_date (date): MM/DD/YYYY of end data for cycle
            set_cycle_id (str): Set the object's cycle_id to the resulting cycle that is returned (either existing or newly created)

        Returns:
            dict: {
                    'name': 'Calendar Year 2022',
                    'start': '2021-01-01T00:00:00-08:00',
                    'end': '2022-01-01T00:00:00-08:00',
                    'organization': 1,
                    'user': 1,
                    'id': 24
                }
        """
        cycles = self.get_cycles()

        # force the name of the cycle to be a string!
        cycle_name = str(cycle_name)

        # note that this picks the first one it finds, even if there are more
        # than one cycle with the same name
        cycle_names = [cycle["name"] for cycle in cycles]
        counts = Counter(cycle_names)
        for i_cycle_name, count in counts.items():
            if count > 1:
                logger.warning(f"More than one cycle named '{i_cycle_name}' exists [found {count}]. Using the first one.")

        selected = None
        for cycle in cycles:
            if cycle["name"] == cycle_name:
                selected = cycle
                break

        if selected is None:
            cycle = self.create_cycle(cycle_name, start_date, end_date)
            # only return the cycle portion of the response so that it
            # matches the result from the "already exists"-case
            selected = cycle

        if set_cycle_id:
            self.cycle_id = selected["id"]

        # to keep the response consistent add back in the status
        return selected

    def get_cycle_by_name(self, cycle_name: str, set_cycle_id: bool = False) -> dict:
        """Set the current cycle by name.

        Args:
            cycle_name (str): name of the cycle to set
            set_cycle_id (bool): set the cycle_id on the object for later use. Defaults to False.

        Returns:
            dict: {
                        'name': 'Calendar Year 2022',
                        'start': '2021-01-01T00:00:00-08:00',
                        'end': '2022-01-01T00:00:00-08:00',
                        'organization': 1,
                        'user': 1,
                        'id': 24
                }
        """
        cycles = self.get_cycles()
        for cycle in cycles:
            if cycle["name"] == cycle_name:
                if set_cycle_id:
                    self.cycle_id = cycle["id"]
                return cycle

        raise ValueError(f"cycle '{cycle_name}' not found")

    def delete_inventory(self) -> dict:
        """USE WITH CAUTION. This will delete all the inventory items in an organization.
        The organization ID is what is set in the instantiated class.
        USE WITH CAUTION.

        Returns:
            dict: {
                    'status': 'success',
                    'message': 'Inventory deleted'
                }
        """
        result = self.client.delete(
            None,
            endpoint="delete_inventory",
            required_pk=False,
            url_args={"ORG_ID": self.client.org_id},
        )
        progress_key = result.get("progress_key", None)

        # wait until delete is complete
        result = self.track_progress_result(progress_key)

        return result

    def delete_cycle(self, cycle_id: str) -> dict:
        """Delete the cycle. This will only work if there are no properties or tax lots in the cycle

        Args:
            cycle_id (str): ID of the cycle to delete

        Returns:
            dict:
        """
        result = self.client.delete(cycle_id, endpoint="cycles")
        progress_key = result.get("progress_key", None)

        # wait until delete is complete
        result = self.track_progress_result(progress_key)

        return result

    def get_or_create_dataset(self, dataset_name: str) -> dict:
        """Get or create a SEED dataset which is used to hold
        data files that are uploaded to SEED.

        Args:
            dataset_name (str): dataset name to get or create. Names can be duplicated!

        Returns:
            dict: resulting dataset record
        """
        post_data = {"name": dataset_name}

        datasets = self.client.list(endpoint="datasets", data_name="datasets")
        for dataset in datasets:
            if dataset["name"] == dataset_name:
                logger.info(f"Dataset already created, returning {dataset['name']}")
                return dataset

        # create a new dataset - this doesn't return the entire dict back
        # so after creating go and get the individual dataset
        dataset = self.client.post(endpoint="datasets", json=post_data)
        selected = {}
        if dataset["status"] == "success":
            selected = self.get_dataset(dataset["id"])
        return selected

    def get_datasets(self) -> list:
        """Get all the datasets in the organization, each with its import files.

        Returns:
            list: dataset records, each with an "importfiles" list
        """
        return self.client.list(endpoint="datasets", data_name="datasets")

    def get_dataset(self, dataset_id: int) -> dict:
        """Get a dataset and the import files that were uploaded to it.

        Args:
            dataset_id (int): ID of the dataset

        Returns:
            dict: dataset record with an "importfiles" list. Each import file reports how far
                it is through the import: `raw_save_done`, `mapping_done`, and `matching_done`.
        """
        return self.client.get(dataset_id, endpoint="datasets", data_name="dataset")

    def get_import_file(self, import_file_id: int) -> dict:
        """Get an import file, including how far it is through the import.

        Args:
            import_file_id (int): ID of the import file

        Returns:
            dict: import file record with `raw_save_done`, `mapping_done`, `matching_done`,
                the target `cycle`, and its parent `dataset`
        """
        return self.client.get(import_file_id, endpoint="import_files", data_name="import_file")

    def upload_datafile(self, dataset_id: int, data_file: str | Path, upload_datatype: str) -> dict:
        """Upload a datafile file

        Args:
            dataset_id (int): id of the SEED dataset to where the data file will be saved
            data_file (str | Path): full path to file
            upload_datatype (str): Type of data in file ('Assessed Raw', 'Portfolio Raw')

        Returns:
            dict: uploaded file record
                {
                    "import_file_id": 54,
                    "success": true,
                    "filename": "data_for_seed.csv"
                }
        """
        params = {
            "import_record": dataset_id,
            "source_type": upload_datatype,
        }

        files_params = [
            ("file", (Path(data_file).name, open(Path(data_file).resolve(), "rb"))),  # noqa: SIM115
        ]

        return self.client.post(
            "upload",
            params=params,
            files=files_params,
        )

    def get_progress(self, progress_key: str) -> dict:
        """Return the current progress of a background task without waiting for it to finish.

        Use this to poll a long-running task (save, map, match, ...) from a caller that
        cannot block, and `track_progress_result` to block until the task is complete.

        Args:
            progress_key (str): the key to check

        Returns:
            dict: progress_result
                {
                    'status': 'parsing',  # 'not-started', 'parsing', 'running', 'success', 'warning', 'error'
                    'status_message': '',
                    'progress': 42,
                    'progress_key': ':1:SEED:save_raw_data:PROG:57',
                    'unique_id': 57,
                    'func_name': 'save_raw_data',
                    'message': None,
                    'stacktrace': None,
                    'summary': None,
                    'total': 1
                }

            SEED reports {'progress': 0, 'status': 'waiting'} for a key it does not know,
            which includes keys that have expired from its cache.
        """
        if not progress_key:
            raise ValueError("No progress key provided")

        return self.client.get(
            None,
            required_pk=False,
            endpoint="progress",
            url_args={"PROGRESS_KEY": progress_key},
        )

    def track_progress_result(self, progress_key) -> dict:
        """Delays the sequence until progress is at 100 percent

        Args:
            progress_key (str): the key to track

        Returns:
            dict: progress_result
                {
                    'status': 'success',  # 'not_started', 'in_progress', 'parsing', 'success', 'error'
                    'status_message': '',
                    'progress': 100,
                    'progress_key': ':1:SEED:save_raw_data:PROG:57',
                    'unique_id': 57,
                    'func_name': 'save_raw_data',
                    'message': None,
                    'stacktrace': None,
                    'summary': None,
                    'total': 1
                }

        """
        if not progress_key:
            raise ValueError("No progress key provided")

        while True:
            try:
                progress_result = self.get_progress(progress_key)
            except _URLArgError:  # retrying cannot fix the key
                raise
            except Exception:  # noqa: BLE001
                logger.error("Other unknown exception caught")
                progress_result = None

            if progress_result and progress_result["progress"] == 100:
                return progress_result

            # wait a couple seconds before checking the status again
            time.sleep(2)

    def get_column_mapping_profiles(self, profile_type: str = "All") -> list:
        """get the list of column mapping profiles. If profile_type is provided
        then return the list of profiles of that type.

        Args:
            profile_type (str, optional): Type of column mappings to return, can be 'Normal', 'BuildingSync Default'. Defaults to 'All', which includes both Normal and BuildingSync.

        Returns:
            list: column mapping profiles
        """
        result = self.client.post(endpoint="column_mapping_profiles_filter")
        indices_to_remove = []
        for index, item in enumerate(result):
            if profile_type == "All":
                continue
            elif item["profile_type"] != profile_type:
                indices_to_remove.append(index)

        # return only the unmarked indices
        if indices_to_remove:
            result = [item for index, item in enumerate(result) if index not in indices_to_remove]

        return result

    def get_column_mapping_profile(self, column_mapping_profile_name: str) -> dict | None:
        """get a specific column mapping profile. Currently, filter does not take an
        argument by name, so return them all and find the one that matches the
        column_mapping_profile_name.

        Args:
            column_mapping_profile_name (str): Name of column_mapping_profile to return

        Returns:
            dict: single column mapping profile
        """
        results = self.client.post(endpoint="column_mapping_profiles_filter")
        for item in results:
            if item["name"] == column_mapping_profile_name:
                return item

        # if nothing, then return none
        return None

    def create_or_update_column_mapping_profile(self, mapping_profile_name: str, mappings: list) -> dict:
        """Create or update an existing mapping profile from a list of mappings

        This only works for 'Normal' column mapping profiles, that is, it does not work for
        BuildingSync column mapping profiles. Use this with caution since it will update
        an already existing profile if it is there.

        Args:
            mapping_profile_name (str): profile name
            mappings (list): list of mappings in the form of
                [
                    {
                        "from_field": "Address 1",
                        "from_units": null,
                        "to_table_name": "PropertyState"
                        "to_field": "address_line_1",
                        "is_omitted": False
                    },
                    {
                        "from_field": "address1",
                        "from_units": null,
                        "to_table_name": "PropertyState"
                        "to_field": "address_line_1",
                    },
                    ...
                ]

            The is_omitted mapping may be absent - it is treated as False if it is not present.
        Returns:
            dict: {
                'id': 1
                'profile_type': 'Normal',
                'name': 'Profile Name',
                'mappings': [
                    ...
                ]
            }
        """
        # see if the column mapping profile already exists
        profile = self.get_column_mapping_profile(mapping_profile_name)
        result = None
        if not profile:
            # The profile doesn't exist, so create a new one. Note that seed does not
            # enforce uniqueness of the name, so we can use the same name for multiple
            # column mapping profiles (for better or worse)
            payload = {
                "name": mapping_profile_name,
                "mappings": mappings,
                "profile_type": "Normal",
            }
            result = self.client.post(endpoint="column_mapping_profiles", json=payload)
        else:
            payload = {
                "mappings": mappings,
            }
            result = self.client.put(profile["id"], endpoint="column_mapping_profiles", json=payload)

        return result

    def create_or_update_column_mapping_profile_from_file(self, mapping_profile_name: str, mapping_file: str | Path) -> dict:
        """creates or updates a mapping profile. The format of the mapping file is a CSV with the following format:

            Raw Columns,    units, SEED Table,    SEED Columns, Omit\n
            PM Property ID,      , PropertyState, pm_property_id, False\n
            Building ID,         , PropertyState, custom_id_1, False\n
            ...\n

        This only works for 'Normal' column mapping profiles, that is, it does not work for
        BuildingSync column mapping profiles. Use this with caution since it will update
        an already existing profile if it is there.

        Args:
            mapping_profile_name (str): Name of the mapping profile that will be created or updated.
            mapping_file (str | Path): Path to the mapping file used to create the mapping profile.

        Returns:
            dict: {
                'id': 1
                'profile_type': 'Normal',
                'name': 'Profile Name',
                'mappings': [
                    ...
                ]
            }
        """
        # grab the mappings from the file, then pass to the other method
        if not Path(mapping_file).exists():
            raise FileNotFoundError(f"Could not find mapping file: {mapping_file}")

        return self.create_or_update_column_mapping_profile(mapping_profile_name, read_map_file(mapping_file))

    def set_import_file_column_mappings(self, import_file_id: int, mappings: list) -> dict:
        """Sets the column mappings onto the import file record.

        Args:
            import_file_id (int): ID of the import file of interest
            mappings (list): list of column mappings in the form of the results of column mapping profiles

        Returns:
            dict: dict of status
        """
        return self.client.post(
            "org_column_mapping_import_file",
            url_args={"ORG_ID": self.client.org_id},
            params={"import_file_id": import_file_id},
            json={"mappings": mappings},
        )

    def get_columns(self, inventory_type: str | None = None, display_units: bool = True) -> dict:
        """Get the list of columns

        The list always holds the columns of both tables. Two SEED behaviors change the
        ``display_name`` values it returns:

        - Columns of the other table than ``inventory_type`` (which SEED defaults to
          ``property``) have the table appended, such as ``"Custom ID 1 (Tax Lot)"``.
        - With ``display_units``, area, EUI, GHG, and water columns have their units
          appended. Pass ``display_units=False`` to get the stored display names, for
          example before comparing or writing them back.

        Args:
            inventory_type (str, optional): ``property`` or ``taxlot``. Defaults to SEED's
                default, ``property``.
            display_units (bool, optional): Append display units to display names.
                Defaults to True.

        Returns:
            dict: {
                    "status": "success",
                    "columns: [{...}]
                  }

        Raises:
            ValueError: If ``inventory_type`` is not ``property`` or ``taxlot``.
        """
        params: dict[str, str] = {}
        if inventory_type is not None:
            if inventory_type not in {"property", "taxlot"}:
                raise ValueError('inventory_type must be "property" or "taxlot"')
            params["inventory_type"] = inventory_type
        if not display_units:
            # SEED parses this with json.loads, so it must be lowercase
            params["display_units"] = "false"
        result = self.client.list(endpoint="columns", **params)
        return result

    def create_column(
        self,
        column_name: str,
        table_name: str = "PropertyState",
        display_name: str | None = None,
        column_description: str | None = None,
        data_type: str = "string",
    ) -> dict:
        """Create an extra data column.

        Wraps SEED's ``POST /api/v3/columns/``. Unlike ``create_extra_data_column``, this
        takes the table name directly and does not look for an existing column first, so
        check ``get_columns`` before calling it. Current SEED rejects a ``column_name``
        that already exists in the table, extra data or not, with a 400. Released SEED
        (3.4.1 and earlier) creates an extra data column named like a built-in one, which
        then breaks the column list, and answers an exact duplicate with a 500.

        Args:
            column_name (str): Name of the column, such as ``"Installation Code"``.
            table_name (str, optional): ``PropertyState`` or ``TaxLotState``. Defaults to
                ``PropertyState``.
            display_name (str, optional): Name shown in SEED. Defaults to SEED's choice,
                the column name.
            column_description (str, optional): Description. Defaults to SEED's choice, the
                column name.
            data_type (str, optional): One of SEED's data types, such as ``string``,
                ``integer``, ``number``, ``date``, ``boolean``, ``area``, or ``eui``.
                Defaults to ``string``.

        Returns:
            dict: {
                "id": 151,
                "name": "Installation Code_151",
                "table_name": "PropertyState",
                "column_name": "Installation Code",
                "display_name": "Installation Code",
                "data_type": "string",
                "is_extra_data": True,
                ...
            }

        Raises:
            ValueError: If the column name is blank or the table name is not
                ``PropertyState`` or ``TaxLotState``.
        """
        if not str(column_name).strip():
            raise ValueError("column_name must not be blank")
        if table_name not in {"PropertyState", "TaxLotState"}:
            raise ValueError('table_name must be "PropertyState" or "TaxLotState"')

        payload: dict[str, Any] = {
            "column_name": column_name,
            "table_name": table_name,
            "data_type": data_type,
        }
        if display_name is not None:
            payload["display_name"] = display_name
        if column_description is not None:
            payload["column_description"] = column_description
        return self.client.post(endpoint="columns", data_name="column", json=payload)

    def update_columns(self, table_name: str, changes: dict[int, dict[str, Any]]) -> dict:
        """Start updating attributes of several columns at once.

        Wraps SEED's ``POST /api/v3/columns/update_multiple/``, which the column settings
        and matching criteria pages use. It returns right away with a progress dict; SEED
        saves the changes in a background task, so poll ``get_progress`` with its
        ``progress_key`` and then re-read the columns to confirm them.

        Things SEED does not check before it returns:

        - Attribute names. An unknown name, such as ``displayName``, is silently ignored.
        - That each column belongs to ``table_name``.
        - Rules that fail during the save, such as an extra data column becoming a
          matching criterion. The task then stops part way, and its progress never
          finishes.

        Changing ``is_matching_criteria`` affects only later imports and matching. It
        does not re-match the inventory already in SEED.

        SEED does not stop a second update of the same columns while the first is still
        saving. Both use the same progress key, so the second resets it and the first
        can then mark it done early. Wait for an update to finish before starting
        another one for the same columns.

        Args:
            table_name (str): ``PropertyState`` or ``TaxLotState``.
            changes (dict): Attribute changes keyed by column ID, such as
                ``{12: {"display_name": "RPUID"}, 15: {"is_matching_criteria": True}}``.

        Returns:
            dict: {
                "status": "not-started",
                "progress": 0,
                "progress_key": ":1:SEED:update_multiple_columns:PROG:1-12-15",
                "func_name": "update_multiple_columns",
                ...
            }

        Raises:
            ValueError: If the table name is invalid or a change is not a dict.
            SEEDError: If SEED was starting another update of the same columns at the
                same moment.
        """
        if table_name not in {"PropertyState", "TaxLotState"}:
            raise ValueError('table_name must be "PropertyState" or "TaxLotState"')
        if not changes:
            raise ValueError("changes must not be empty")
        payload_changes: dict[str, dict[str, Any]] = {}
        for column_id, column_changes in changes.items():
            if not isinstance(column_changes, dict) or not column_changes:
                raise ValueError(f"changes for column {column_id} must be a non-empty dict")
            payload_changes[str(int(column_id))] = column_changes

        result = self.client.post(
            endpoint="columns_update_multiple",
            data_name="all",
            json={"table_name": table_name, "changes": payload_changes},
        )
        # SEED answers a request that arrives while it is starting another update of the
        # same columns with {"error": "locked", ...} and a 200, which looks like success.
        if isinstance(result, dict) and result.get("error") == "locked":
            raise SEEDError("SEED was starting another update of these columns; try again in a moment")
        return result

    def get_matching_criteria_columns(self) -> dict:
        """Return the names of the columns SEED matches records on, by table.

        Returns:
            dict: {
                "PropertyState": ["custom_id_1", "pm_property_id"],
                "TaxLotState": ["custom_id_1", "jurisdiction_tax_lot_id"]
            }. A table with no matching criteria is left out.
        """
        return self.client.get(
            None,
            required_pk=False,
            endpoint="organizations_matching_criteria_columns",
            url_args={"PK": self.client.org_id},
            data_name="all",
        )

    def create_extra_data_column(
        self,
        column_name: str,
        display_name: str,
        inventory_type: str,
        column_description: str,
        data_type: str,
    ) -> dict:
        """Create an extra data column. If column exists, skip

        Args:
            'column_name': 'project_type',
            'display_name': 'Project Type',
            'inventory_type': 'Property' or 'Taxlot',
            'column_description': 'Project Type (New or Retrofit)',
            'data_type': 'string',

        Returns:
            dict:{
                    "status": "success",
                    "column": {
                      "id": 151,
                      "name": "project_type_151",
                        ...
                    }
                  }
        """
        # get extra data columns (only)
        result = self.client.list(endpoint="columns")
        columns = result["columns"]
        extra_data_cols = [item for item in columns if item["is_extra_data"]]

        # see if extra data column already exists (for now don't update it, just skip it)
        res = list(filter(lambda extra_data_cols: extra_data_cols["column_name"] == column_name, extra_data_cols))
        if res:
            # column already exists
            result = {"status": "noop", "message": "column already exists"}
        else:
            # create
            payload = {
                "column_name": column_name,
                "display_name": display_name,
                "table_name": "PropertyState" if inventory_type == "Property" else "TaxLotState",
                "column_description": column_description,
                "data_type": data_type,
                "organization_id": self.get_org_id(),
            }
            result = self.client.post(endpoint="columns", json=payload)

        return result

    def create_extra_data_columns_from_file(self, columns_csv_filepath: str | Path) -> list:
        """Create extra data columns from a csv file. if column exist, skip.

        Args:
            columns_csv_filepath (str | Path): path to a CSV file
            file is expected to have headers: column_name, display_name, column_description,

            See example file at tests/data/test-seed-create-columns.csv

        Returns:
            list:[{
                    "status": "success",
                    "column": {
                      "id": 151,
                      "name": "project_type_151",
                        ...
                    }
                  }]
        """
        # open file in read mode
        with open(columns_csv_filepath) as f:
            dict_reader = DictReader(f)
            columns = list(dict_reader)

        results = []
        for col in columns:
            result = self.create_extra_data_column(**col)
            results.append(result)

        return results

    def get_meters(self, property_id: int) -> list:
        """Return the list of meters assigned to a property (the property view id).
        Note that meters are attached to the property (not the state nor the property view).

        Args:
            property_id (int): the property VIEW id. SEED looks up the view's property, so every
                view of the property returns the same meters.

        Returns:
            dict: [
                {
                    'id': 584,
                    'type': 'Cost',
                    'source': 'PM',
                    'source_id': '1',
                    'scenario_id': None,
                    'scenario_name': None
                },
                ...
            ]
        """
        meters = self.client.get(None, required_pk=False, endpoint="properties_meters", url_args={"PK": property_id})
        return meters

    def get_meter(self, property_view_id: int, meter_type: str, source: str, source_id: str) -> dict | None:
        """get a meter for a property view.

        Args:
            property_view_id (int): property view id
            meter_type (str): Type of meter, based off the enums in the SEED Meter model
            source (str): "Manual Entry", "Portfolio Manager", "GreenButton", or "BuildingSync"
            source_id (str): Identifier, if GreenButton, then format is xpath like

        Returns:
            dict: meter object
        """
        # return all the meters for the property and see if the meter exists, if so, return it
        meters = self.get_meters(property_view_id)
        for meter in meters:
            if meter["type"] == meter_type and meter["source"] == source and meter["source_id"] == source_id:
                return meter
        return None

    def get_or_create_meter(
        self,
        property_view_id: int,
        meter_type: str,
        source: str,
        source_id: str,
        connection_type="Imported",
    ) -> dict[Any, Any] | None:
        """get or create a meter for a property view.

        Args:
            property_view_id (int): property view id
            meter_type (str): Type of meter, based off the enums in the SEED Meter model
            source (str): "Manual Entry", "Portfolio Manager", "GreenButton", or "BuildingSync"
            source_id (str): Identifier, if GreenButton, then format is xpath like
            connection_type (str): "Imported" (default) or "Exported"

        Returns:
            dict: meter object
        """
        # return all the meters for the property and see if the meter exists, if so, return it
        meter = self.get_meter(property_view_id, meter_type, source, source_id)
        if meter:
            return meter
        return self.create_meter(property_view_id, meter_type, source, source_id, connection_type=connection_type)

    def create_meter(
        self,
        property_view_id: int,
        meter_type: str,
        source: str,
        source_id: str,
        connection_type: str = "Imported",
    ) -> dict:
        """Create a meter on a property, without looking for an existing one.

        Wraps SEED's ``POST /api/v3/properties/{property_view_id}/meters/``. The meter belongs to
        the view's property, so every view of the property shares it. SEED never deduplicates
        meters, so list them with ``get_meters`` first and match on type, source, and source_id,
        as ``get_or_create_meter`` does. A meter with no readings makes SEED's yearly meter usage
        fail for its property, so give it readings right away.

        Args:
            property_view_id (int): property view id
            meter_type (str): SEED's display name for the type, such as ``"Electric - Grid"``.
            source (str): ``"Manual Entry"``, ``"Portfolio Manager"``, ``"GreenButton"``, or ``"BuildingSync"``.
            source_id (str): the meter's identifier within its source, such as a utility account
                number, or ``""`` for none.
            connection_type (str, optional): ``"Imported"`` (default) or ``"Exported"``. SEED's
                other connection types need a service, and creating a meter with them fails.

        Returns:
            dict: the created meter, with its ``id``.

        Raises:
            ValueError: If ``meter_type`` or ``source`` is blank, ``source_id`` is not a string or has
                surrounding whitespace (SEED trims it, so ``get_meter`` would never match the meter
                again), or ``connection_type`` is not ``"Imported"`` or ``"Exported"``.
            SEEDError: If SEED's answer has no meter id.
        """
        for name, value in (("meter_type", meter_type), ("source", source)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must not be blank")
        if not isinstance(source_id, str) or source_id != source_id.strip():
            raise ValueError('source_id must be a string without surrounding whitespace ("" for none)')
        if connection_type not in {"Imported", "Exported"}:
            raise ValueError('connection_type must be "Imported" or "Exported"')
        payload = {"type": meter_type, "source": source, "source_id": source_id, "connection_type": connection_type}
        meter = self.client.post(endpoint="properties_meters", url_args={"PK": property_view_id}, data_name="all", json=payload)
        if not isinstance(meter, dict) or meter.get("id") is None:
            raise SEEDError("SEED's answer to creating the meter has no meter id")
        return meter

    def delete_meter(self, property_view_id: int, meter_id: int) -> None:
        """Delete a meter from the property, with all of its readings.

        Args:
            property_view_id (int): property view id
            meter_id (int): meter id

        Returns:
            None: SEED answers with no content.
        """
        return self.client.delete(meter_id, endpoint="properties_meters", url_args={"PK": property_view_id})

    def get_meter_readings(self, property_view_id: int, meter_id: int) -> list[dict]:
        """Return every reading stored on a meter, as SEED stores it.

        Wraps SEED's ``GET /api/v3/properties/{property_view_id}/meters/{meter_id}/readings/``. The
        list is not paginated and is ordered by start time, then end time. Each reading's
        ``reading`` is the stored value (kBtu for energy, kGal for water), with the
        ``source_unit`` and ``conversion_factor`` it was written with; ``start_time`` and
        ``end_time`` carry the SEED server's local UTC offset. SEED's ``units``,
        ``converted_value``, and ``converted_units`` fields assume an electric meter.

        Args:
            property_view_id (int): property view id
            meter_id (int): meter id

        Returns:
            list[dict]: the meter's readings.
        """
        readings = self.client.get(
            None,
            required_pk=False,
            endpoint="properties_meters_reading",
            url_args={"PK": property_view_id, "METER_PK": meter_id},
            data_name="all",
        )
        if not isinstance(readings, list):
            raise SEEDError("SEED's answer for the meter's readings is not a list")
        return readings

    def upsert_meter_readings_bulk(self, property_view_id: int, meter_id: int, data: list) -> list:
        """Upsert meter readings for a property's meter with the bulk method.

        SEED matches each reading to a stored one by its exact start and end time and overwrites
        that reading, and it stores ``reading`` as sent: send it already converted (see
        ``pyseed.meter_utils.meter_conversion_factor``), with naive local start and end times.

        Args:
            property_view_id (int): property view id
            meter_id (int): meter id
            data (list): list of dictionaries of meter readings

        Returns:
            list: the readings SEED stored, in the order sent
        """
        # get the meter data for the property
        readings = self.client.post(
            endpoint="properties_meters_reading",
            url_args={"PK": property_view_id, "METER_PK": meter_id},
            json=data,
        )
        return readings

    def create_element(self, property_id: int, data: dict[Any, Any]) -> dict:
        """Create an element for a property.

        This only creates: SEED answers an element id that already exists in the organization
        with a 400. To create or update many elements, use ``upsert_elements_bulk``.

        Args:
            property_id (int): property id (not the property view id)
            data (dict[Any, Any]): dictionary of element data

        Returns:
            dict: element object
        """
        # get the element data for the property
        element = self.client.post(
            endpoint="properties_elements",
            url_args={"PK": property_id},
            json=data,
        )
        return element

    def get_property_elements(self, property_id: int) -> list[dict]:
        """Return every element of a property.

        Wraps SEED's ``GET /api/v3/properties/{property_id}/elements/``, which is not paginated.
        ``property_id`` is the property id, not a property view id: elements belong to the
        property, so every cycle's view shares them. ``get_property(view_id)["property"]["id"]``
        gives the property id of a view.

        Args:
            property_id (int): property id

        Returns:
            list[dict]: the elements, each with ``id`` (the element id), ``code`` (its Uniformat
            code), ``created``, ``modified``, ``description``, ``installation_date``,
            ``condition_index``, ``remaining_service_life``, ``replacement_cost``,
            ``manufacturing_date``, and ``extra_data``. They leave out ``property``, which is
            ``property_id`` for all of them; ``get_element`` and ``get_elements`` include it.
        """
        elements = self.client.get(None, required_pk=False, endpoint="properties_elements", url_args={"PK": property_id}, data_name="all")
        if not isinstance(elements, list):
            raise SEEDError("SEED's answer for the property's elements is not a list")
        return elements

    def get_elements(self, page: int = 1, per_page: int = 25) -> dict:
        """Return one page of the organization's elements.

        Wraps SEED's ``GET /api/v3/elements/``. It covers the elements of the properties in the
        user's access level and below, ordered by installation date, newest first.

        Args:
            page (int, optional): page number, from 1. Defaults to 1.
            per_page (int, optional): elements per page. Defaults to 25.

        Returns:
            dict: {"page", "num_pages", "total", "has_next", "has_previous", "start", "end", "results": [...]}
        """
        if page < 1 or per_page < 1:
            raise ValueError("page and per_page must be at least 1")
        result = self.client.list(endpoint="elements", data_name="all", page=page, per_page=per_page)
        if not isinstance(result, dict) or not isinstance(result.get("results"), list):
            raise SEEDError("SEED's answer for the organization's elements is not a page of results")
        return result

    def get_element(self, element_id: str) -> dict | None:
        """Return the organization's element with this id, or None if there is none.

        Wraps SEED's ``GET /api/v3/elements/{element_id}/``. Element ids are unique in the
        organization. SEED also answers None (404) for an element on a property outside the
        user's access level.

        Args:
            element_id (str): the element id

        Returns:
            dict | None: the element, or None if SEED has no such element for this user.

        Raises:
            ValueError: If the id is blank, has surrounding whitespace, or contains "/" or ".", or is
                "bulk" or "filter": SEED cannot look those up.
        """
        if not isinstance(element_id, str) or not element_id or element_id != element_id.strip():
            raise ValueError("element_id must be a non-blank string without surrounding whitespace")
        if "/" in element_id or "." in element_id or element_id in {"bulk", "filter"}:
            raise ValueError(
                f'SEED cannot look up element id {element_id!r}: ids with "/" or ".", and "bulk" and "filter", are not addressable'
            )
        try:
            element = self.client.list(endpoint="elements_detail", url_args={"ELEMENT_ID": quote(element_id, safe="")}, data_name="all")
        except SEEDError as exc:
            if exc.status_code == 404:
                return None
            raise
        if not isinstance(element, dict):
            raise SEEDError("SEED's answer for the element is not an element")
        return element

    def upsert_elements_bulk(self, elements: list[dict[str, Any]]) -> dict:
        """Create or update up to 1000 elements in one request.

        Wraps SEED's ``POST /api/v3/elements/bulk/``. SEED matches each item to an existing element
        by its id, in the whole organization, and validates the whole batch before writing it in
        one transaction, so a batch is written entirely or not at all.

        Each item is ``{"property_id", "id", "code", ...}``: ``property_id`` is the property id
        (not a view id), ``id`` the element id (at most 36 characters, unique in the
        organization), and ``code`` a Uniformat code (see ``get_uniformat_codes``). Optional:
        ``description``, ``installation_date`` and ``manufacturing_date`` ("YYYY-MM-DD"),
        ``condition_index`` (0 to 100), ``remaining_service_life``, ``replacement_cost`` (0 or
        more), and ``extra_data`` (a flat object).

        An update replaces the element: optional fields left out of the item are cleared, and
        ``extra_data`` is replaced, not merged. An item whose id belongs to an element on another
        property moves that element to ``property_id``.

        Only SEED develop builds from 2026-10-06 (commit 4cd160ea1) have this endpoint; no release
        does yet, and those builds still report version 3.4.1.

        Args:
            elements (list[dict]): the items, 1 to 1000.

        Returns:
            dict: {"added": int, "updated": int}, as SEED counted them before writing.

        Raises:
            ValueError: If ``elements`` is empty, has more than 1000 items, holds an item that is
                not a dict or has no id, an id with surrounding whitespace, or two items with the
                same id, or cannot be sent as JSON.
            SEEDVersionError: If the connected SEED has no bulk element endpoint.
            SEEDError: If SEED refuses the batch. The error has SEED's message and HTTP status but not
                the batch; a 404 means a property or an existing element is outside the user's access.
        """
        if not isinstance(elements, list) or not elements:
            raise ValueError("elements must be a non-empty list")
        if len(elements) > ELEMENTS_BULK_MAX:
            raise ValueError(f"elements must have at most {ELEMENTS_BULK_MAX} items, not {len(elements)}")
        seen: set[str] = set()
        for index, item in enumerate(elements):
            if not isinstance(item, dict) or item.get("id") is None:
                raise ValueError(f"elements[{index}] must be a dict with an id")
            element_id = str(item["id"])
            if not element_id.strip() or element_id != element_id.strip():
                raise ValueError(f"elements[{index}] has an id with surrounding whitespace or a blank id; SEED trims ids")
            if element_id in seen:
                raise ValueError(f"elements[{index}] repeats element id {element_id!r}")
            seen.add(element_id)
        try:
            json.dumps(elements, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"elements must hold only values that can be sent as JSON: {exc}") from None

        failure: SEEDError | SEEDVersionError | None = None
        try:
            answer = self.client.post(endpoint="elements_bulk", data_name="all", json=elements)
        except SEEDError as exc:
            failure = _bulk_elements_error(exc)
        if failure is not None:
            # Raised outside the except block, so the original error, which lists the whole batch, is not its context.
            raise failure
        if not isinstance(answer, dict) or not isinstance(answer.get("added"), int) or not isinstance(answer.get("updated"), int):
            raise SEEDError("SEED's answer to the bulk element upsert does not say how many elements it added and updated")
        return {"added": answer["added"], "updated": answer["updated"]}

    def get_uniformat_codes(self) -> list[dict]:
        """Return SEED's Uniformat codes, which element codes must be one of.

        Wraps SEED's ``GET /api/v3/uniformat/``, which is not paginated or organization-specific.
        Codes have 1, 3, 5, or 7 characters; a code's parent is the code without its last two
        characters (one letter for level 2).

        Returns:
            list[dict]: each ``{"id": code, "category", "definition", "imperial_units", "metric_units",
            "quantity_definition", "parent"}``.
        """
        codes = self.client.list(endpoint="uniformat", data_name="all")
        if not isinstance(codes, list):
            raise SEEDError("SEED's answer for the Uniformat codes is not a list")
        return codes

    def get_meter_data(self, property_id, interval: str = "Exact", excluded_meter_ids: list | None = None):
        """Return the meter data from the property.

        Args:
            property_id (_type_): property view id
            interval (str, optional): How to aggregate the data, can be 'Exact', 'Month', or 'Year'. Defaults to 'Exact'.
            excluded_meter_ids (list, optional): IDs to exclude. Defaults to [].
        """
        if excluded_meter_ids is None:
            excluded_meter_ids = []
        payload = {
            "interval": interval,
            "excluded_meter_ids": excluded_meter_ids,
        }
        meter_data = self.client.post(endpoint="properties_meter_usage", url_args={"PK": property_id}, json=payload)
        return meter_data

    def get_annual_energy_from_meter_data(
        self,
        property_id: int,
        year: int | None = None,
        excluded_meter_ids: list[int] | None = None,
        country: str | None = None,
    ) -> dict[str, Any]:
        """Return a property's annual electricity and natural gas totals in kBtu.

        SEED gives the yearly totals in the organization's display units, which are converted
        back to kBtu with SEED's own factors (see ``annual_energy_from_meter_data``). When a
        unit's factor depends on the country and ``country`` ("US" or "CAN") is not given, it
        is read from the organization's ``thermal_conversion_assumption``.

        Args:
            property_id (int): ID of the property view.
            year (int, optional): Year to return; the latest available year by default.
            excluded_meter_ids (list[int], optional): Meter IDs to leave out.
            country (str, optional): "US" or "CAN", to skip reading the organization.
        """
        meter_data = {
            "meters": self.get_meters(property_id),
            "usage": self.get_meter_data(
                property_id,
                interval="Year",
                excluded_meter_ids=excluded_meter_ids or [],
            ),
        }
        if country is None and meter_usage_needs_country(meter_data):
            country = self._meter_country()
        return annual_energy_from_meter_data(meter_data, year=year, country=country)

    def _meter_country(self) -> str:
        """The organization's meter factor country ("US" or "CAN"), from its ``thermal_conversion_assumption``."""
        # Read in its own call, so the full organization is gone before a refused value raises.
        return meter_country(self._thermal_conversion_assumption())

    def _thermal_conversion_assumption(self) -> Any:
        """The organization's ``thermal_conversion_assumption``, 1 (US) when it has none.

        Only the full organization has the setting. It also holds the organization's decrypted
        credentials, so nothing else of it is kept.
        """
        organization = self.get_organization(brief=False)
        assumption = organization.get("thermal_conversion_assumption") if isinstance(organization, dict) else None
        # SEED's default is 1 (US).
        return 1 if assumption is None else assumption

    def start_save_data(self, import_file_id: int, multiple_cycle_upload: bool = False) -> dict:
        """start the background process to save the data file to the database.
        This is the state before the mapping. If multiple_cycle_upload is set to True, then the
        importing file's year_ending column will be used to determine the cycle. Note that the
        cycles must be created in SEED for the multiple cycle upload to work correctly

        Args:
            import_file_id (int): id of the import file to save
            multiple_cycle_upload (bool): whether to use multiple cycle upload.

        Returns:
            dict: progress key
                {
                    "status": "success",
                    "progress_key": ":1:SEED:start_save_data:PROG:90",
                    "unique_id": "90",
                }
        """
        return self.client.post(
            "import_files_start_save_data_pk",
            url_args={"PK": import_file_id},
            json={"cycle_id": self.cycle_id, "multiple_cycle_upload": multiple_cycle_upload},
        )

    def start_map_data(self, import_file_id: int) -> dict:
        """start the background process to save the data file to the database.
        This is the state before the mapping.

        Args:
            import_file_id (int): id of the import file to save

        Returns:
            dict: progress key
                {
                    "status": "success",
                    "progress_key": ":1:SEED:map_data:PROG:90",
                    "unique_id": "90",
                }
        """
        return self.client.post(
            "import_files_start_map_data_pk",
            url_args={"PK": import_file_id},
            json={"remap": True},
        )

    def start_system_matching_and_geocoding(self, import_file_id: int) -> dict:
        """start the background process save mappings and start system matching/geocoding.
        This is the state after the mapping.

        Args:
            import_file_id (int): id of the import file to save

        Returns:
            dict: progress key
                {
                    "progress_data": {
                        "status": "success",
                        "status_message": "Pairing data",
                        "progress": 100,
                        "progress_key": ":1:SEED:match_buildings:PROG:106",
                        "unique_id": "106",
                        "func_name": "match_buildings",
                        "message": null,
                        "stacktrace": null,
                        "summary": null,
                        "total": 5
                    },
                    "sub_progress_data": {
                        "status": "not-started",
                        "status_message": "",
                        "progress": 0,
                        "progress_key": ":1:SEED:match_sub_progress:PROG:106",
                        "unique_id": "106",
                        "func_name": "match_sub_progress",
                        "message": null,
                        "stacktrace": null,
                        "summary": null,
                        "total": 100
                    }
                }
        """
        return self.client.post("import_files_start_matching_pk", url_args={"PK": import_file_id})

    def get_matching_results(self, import_file_id: int) -> dict:
        """matching results summary

        Args:
            import_file_id (int): ID of the import file

        Returns:
            dict: {
                'initial_incoming': 0,
                'duplicates_against_existing': 0,
                'duplicates_within_file': 0,
                'merges_against_existing': 0,
                'merges_between_existing': 0,
                'merges_within_file': 0,
                'new': 0,
                'geocoded_high_confidence': 0,
                'geocoded_low_confidence': 0,
                'geocoded_manually': 0,
                'geocode_not_possible': 0
            }
        """
        return self.client.get(
            None,
            required_pk=False,
            endpoint="import_files_matching_results",
            url_args={"PK": import_file_id},
        )

    def check_meters_tab_exist(self, import_file_id: int) -> bool:
        """Check if the imported file has a meter and meter readings tab. If so
        this tab can be used to import meter data into SEED.

        Args:
            import_file_id (int): ID of the import file to check

        Returns: bool
        """
        response = self.client.get(
            None,
            required_pk=False,
            endpoint="import_files_check_meters_tab_exists_pk",
            url_args={"PK": import_file_id},
        )
        # if the data is set to True, then return such
        return response

    def get_pm_report_template_names(self, pm_username: str, pm_password: str) -> dict:
        """Download the PM report templates.

        Args:
            pm_username (str): username for Energystar Portfolio Manager
            pm_password (str): password for Energystar Portfolio Manager

        Sample return shown below.
        Returns: dict: {
            "status": "success",
            "templates": [
                {
                    'id': 4438244,
                    'name': '179D Test',
                    'date': '7/03/2023 1:09 PM',
                    'timestamp': 1688404158086,
                    'hasData': 1,
                    'newReport': 0,
                    'pending': 0,
                    'errored': 0,
                    'type': 0,
                    'subtype': 4,
                    'hasSiteEUIOrWaterUseNAMessages': False,
                    'children': [],
                    'hasChildrenRows': False,
                    'countOfChildrenRows': 0,
                    'z_seed_child_row': False,
                    'display_name': '179D Test'
                }
            ],
        }
        """
        response = self.client.post(
            endpoint="portfolio_manager_report_templates",
            json={"username": pm_username, "password": pm_password},
        )
        # Return the report templates
        return response

    def download_pm_report(
        self,
        pm_username: str,
        pm_password: str,
        pm_template: dict,
        to_filepath: str | Path,
    ) -> None:
        """Download a PM report.

        Args:
            pm_username (str): username for Energystar Portfolio Manager
            pm_password (str): password for Energystar Portfolio Manager
            pm_template (dict): the full template object dict returned from get_pm_report_template_names
            to_filepath (str | Path): Destination file path where the generated XLSX report
                will be saved.

        Returns:
            None: This method saves the report to ``to_filepath`` and does not return a value.
        """
        response = self.client.post(
            endpoint="portfolio_manager_report",
            json={"username": pm_username, "password": pm_password, "template": pm_template},
        )

        # Get the "properties" key from the dictionary.
        properties = response["properties"]

        # Create an XLSX workbook object.
        workbook = Workbook()

        # Create a sheet object in the workbook.
        sheet = workbook.active

        # Get the header row from the API response.
        header_row = []
        for prop in properties:
            for key in prop:
                if key not in header_row:
                    header_row.append(key)

        # Write the header row to the sheet object.
        if sheet:
            sheet.append(header_row)

        # Loop over the list of dictionaries and write the data to the sheet object.
        for prop in properties:
            row = []
            for key in header_row:
                row.append(prop.get(key))
            if sheet:
                sheet.append(row)

        # Save the workbook object.
        workbook.save(to_filepath)

    def import_files_reuse_inventory_file_for_meters(self, import_file_id: int) -> dict:
        """Reuse an import file to create all the meter entries. This method is used
        for ESPM related data files. The result will be another import_file ID for the
        meters that will then need to be "re-saved". Note that the returning import_file_id
        is not the same as the argument import file.

        Args:
            import_file_id (int): ID of the import file to reuse.

        Returns:
            dict: {
              "status": "success",
              "import_file_id": 16
            }
        """
        payload = {"import_file_id": import_file_id}
        response = self.client.post(endpoint="import_files_reuse_inventory_file_for_meters", json=payload)
        return response

    def upload_meters_datafile(
        self,
        dataset_name: str,
        datafile: str | Path,
        datafile_type: str = "PM Meter Usage",
    ) -> dict:
        # upload file
        dataset = self.get_or_create_dataset(dataset_name)
        result = self.upload_datafile(dataset["id"], datafile, datafile_type)
        import_file_id = result["import_file_id"]

        # start processing
        save_result = self.start_save_data(import_file_id)
        progress_key = save_result.get("progress_key", None)

        # wait until upload is complete
        result = self.track_progress_result(progress_key)

        return result

    def upload_and_match_datafile(
        self,
        dataset_name: str,
        datafile: str | Path,
        column_mapping_profile_name: str,
        column_mappings_file: str | Path,
        import_meters_if_exist: bool = False,
        **kwargs,
    ) -> dict:
        """Upload a file to the cycle_id that is defined in the constructor. This carries the
        upload of the file through the whole ingestion process (map, merge, pair, geocode).

        Args:
            dataset_name (str): Name of the dataset to upload to
            datafile (str | Path): Full path to the datafile to upload
            column_mapping_profile_name (str): Name of the column mapping profile to use
            column_mappings_file (str | Path): Mapping file that will be uploaded to the column_mapping_profile_name
            import_meters_if_exist (bool): If true, will import meters from the meter tab if they exist in the datafile. Defaults to False.

        Kwargs:
            datafile_type (str): Type of datafile
            multiple_cycle_upload (bool): Whether to use multiple cycle upload. Defaults to False.


        Returns:
            dict: {
                matching summary
            }
        """
        datafile_type = kwargs.pop("datafile_type", "Assessed Raw")
        dataset = self.get_or_create_dataset(dataset_name)
        result = self.upload_datafile(dataset["id"], datafile, datafile_type)
        import_file_id = result["import_file_id"]
        multiple_cycle_upload = kwargs.pop("multiple_cycle_upload", False)

        # start processing
        result = self.start_save_data(import_file_id, multiple_cycle_upload)
        progress_key = result.get("progress_key", None)

        # wait until upload is complete
        result = self.track_progress_result(progress_key)

        # create/retrieve the column mappings
        result = self.create_or_update_column_mapping_profile_from_file(column_mapping_profile_name, column_mappings_file)

        # set the column mappings for the dataset
        result = self.set_import_file_column_mappings(import_file_id, result["mappings"])

        # now start the mapping
        result = self.start_map_data(import_file_id)
        progress_key = result.get("progress_key", None)

        # wait until upload is complete
        result = self.track_progress_result(progress_key)

        # save the mappings, call system matching/geocoding
        result = self.start_system_matching_and_geocoding(import_file_id)
        progress_data = result.get("progress_data", None)
        if progress_data is None:
            raise ValueError("progress_data is None, unable to retrieve progress_key")

        progress_key = progress_data.get("progress_key", None)

        # wait until upload is complete
        result = self.track_progress_result(progress_key)

        # return summary
        matching_results = self.get_matching_results(import_file_id)

        # check if we need to import meters and if they exist
        if import_meters_if_exist and self.check_meters_tab_exist(import_file_id):
            reuse_file = self.import_files_reuse_inventory_file_for_meters(import_file_id)

            meter_import_file_id = reuse_file["import_file_id"]

            result = self.start_save_data(meter_import_file_id)
            progress_key = result.get("progress_key", None)

            # wait until upload is complete
            result = self.track_progress_result(progress_key)

        return matching_results

    def retrieve_at_building_and_update(self, audit_template_building_id: int, cycle_id: int, seed_id: int) -> dict:
        """Connect to audit template and retrieve audit XML by building ID

        Args:
            audit_template_building_id (int): ID of the building in the audit template
            cycle_id (int): Cycle ID in SEED
            seed_id (int): PropertyView ID in SEED

        Returns:
            dict: Response from the SEED API
        """

        # api/v3/audit_template/pk/get_building_xml
        response = self.client.get(
            None,
            required_pk=False,
            endpoint="audit_template_building_xml",
            url_args={"PK": audit_template_building_id},
        )

        if response["status"] == "success":
            # now post to api/v3/properties/PK/update_with_buildingsync
            xml_file = response["content"]
            filename = "at_" + str(int(time.time() * 1000)) + ".xml"
            files = [("file", (filename, xml_file)), ("file_type", (None, 1))]

            response = self.client.put(
                None,
                required_pk=False,
                endpoint="properties_update_with_buildingsync",
                url_args={"PK": seed_id},
                files=files,
                cycle_id=cycle_id,
            )

        return response

    def retrieve_at_submission_and_update(
        self,
        audit_template_submission_id: int,
        cycle_id: int,
        seed_id: int,
        report_format: str = "pdf",
        filename: str | None = None,
    ) -> dict:
        """Connect to audit template and retrieve audit report by submission ID

        Args:
            audit_template_submission_id (int): ID of the AT submission report (different than building ID)
            cycle_id (int): Cycle ID in SEED (needed for XML but not actually for PDF)
            seed_id (int): PropertyView ID in SEED
            report_format (str): pdf or xml report, defaults to pdf
            filename (str): filename to use to upload to SEED

        Returns:
            dict: Response from the SEED API
            including the PDF file (if that format was requested)
        """

        # api/v3/audit_template/pk/get_submission
        # accepts pdf or xml

        response = self.client.get(
            None,
            required_pk=False,
            endpoint="audit_template_submission",
            url_args={"PK": audit_template_submission_id},
            report_format=report_format,
        )

        if response["status"] == "success":
            if report_format.lower() == "pdf":
                # for PDF, store pdf report as inventory document
                pdf_file = response["content"]
                if not filename:
                    filename = "at_submission_report_" + str(audit_template_submission_id) + ".pdf"
                files = [("file", (filename, pdf_file)), ("file_type", (None, 1))]
                response2 = self.client.put(
                    None,
                    required_pk=False,
                    endpoint="properties_upload_inventory_document",
                    url_args={"PK": seed_id},
                    files=files,
                )
                response2["pdf_report"] = pdf_file
            else:
                # assume XML. for XML, update property with BuildingSync
                # now post to api/v3/properties/PK/update_with_buildingsync
                xml_file = response["content"]
                if not filename:
                    filename = "at_" + str(int(time.time() * 1000)) + ".xml"

                files = [("file", (filename, xml_file)), ("file_type", (None, 1))]

                response2 = self.client.put(
                    None,
                    required_pk=False,
                    endpoint="properties_update_with_buildingsync",
                    url_args={"PK": seed_id},
                    files=files,
                    cycle_id=cycle_id,
                )

        return response2

    def retrieve_portfolio_manager_property(
        self,
        username: str,
        password: str,
        pm_property_id: int,
        save_file_name: str | Path,
    ) -> dict:
        """Connect to portfolio manager and download an individual properties data in Excel format

        Args:
            username (str): ESPM login username
            password (str): ESPM password
            pm_property_id (int): ESPM ID of the property to download
            save_file_name (str | Path): Location to save the file, preferably an absolute path

        Returns:
            dict: Did the file download?
        """
        save_file_name = Path(save_file_name)
        if save_file_name.exists():
            raise FileExistsError(f"Save filename already exists, save to a new file name: {save_file_name}")

        response = self.client.post(
            "portfolio_manager_property_download",
            json={"username": username, "password": password},
            url_args={"PK": pm_property_id},
        )
        result = {"status": "error"}
        # save the file to the location that was passed
        # note that the data are returned directly (the ESPM URL directly downloads the file)
        if isinstance(response, bytes):
            with open(save_file_name, "wb") as f:
                f.write(response)
                result["status"] = "success"
        return result

    def retrieve_portfolio_manager_meters(
        self,
        username: str,
        password: str,
        pm_property_ids: list[str],
        start_date: date,
        end_date: date,
        save_file_name: str | Path,
    ) -> dict:
        """Connect to portfolio manager and download an individual meters data in Excel format

        Args:
            username (str): ESPM login username
            password (str): ESPM password
            pm_property_ids (list(str)): property whoms meters to download
            start_date (date): start_date from meter readings
            end_date (date): end_date from meter readings
            save_file_name (str | Path): Location to save the file, preferably an absolute path

        Returns:
            dict: Did the file download?
        """
        save_file_name = Path(save_file_name)
        if save_file_name.exists():
            raise FileExistsError(f"Save filename already exists, save to a new file name: {save_file_name}")

        response = self.client.post(
            "portfolio_manager_meter_download",
            json={
                "username": username,
                "password": password,
                "property_ids": pm_property_ids,
                "start_date": start_date.strftime("%m/%d/%Y"),
                "end_date": end_date.strftime("%m/%d/%Y"),
            },
        )
        result = {"status": "error"}
        # save the file to the location that was passed
        # note that the data are returned directly (the ESPM URL directly downloads the file)
        if isinstance(response, bytes):
            with open(save_file_name, "wb") as f:
                f.write(response)
                result["status"] = "success"
        return result

    def import_portfolio_manager_property(
        self,
        seed_id: int,
        cycle_id: int,
        mapping_profile_id: int,
        file_path: str | Path,
    ) -> dict:
        """Import the downloaded xlsx file into SEED on a specific propertyID
        Args:
            seed_id (int): Property view ID to update with the ESPM file
            cycle_id (int): Cycle ID
            mapping_profile_id (int): Column Mapping Profile ID
            file_path (str | Path): path to file downloaded from the retrieve_portfolio_manager_report method above
        ESPM file will have meter data that we want to handle (electricity and natural gas)
        in the 'Meter Entries' tab"""

        files_params = [
            ("file", (Path(file_path).name, open(Path(file_path).resolve(), "rb"))),  # noqa: SIM115
        ]

        response = self.client.put(
            None,
            required_pk=False,
            endpoint="property_update_with_espm",
            url_args={"PK": seed_id},
            files=files_params,
            cycle_id=cycle_id,
            mapping_profile_id=mapping_profile_id,
        )

        return response

    def retrieve_analyses_for_property(self, property_id: int) -> dict:
        """Retrieve a list of all the analyses for a single property id. Since this
        is a property ID, then it is all the analyses for the all cycles. Note that this endpoint
        requires the passing of the organization id as a query parameter, otherwise it fails.

        Args:
            property_id (int): Property view id to return the list of analyses

        Returns:
            dict: list of all the analyses that have run (or failed) for the property view
        """
        return self.client.get(
            None,
            required_pk=False,
            endpoint="properties_analyses",
            url_args={"PK": property_id},
            include_org_id_query_param=True,
        )

    def retrieve_analysis_result(self, analysis_id: int, analysis_view_id: int) -> dict:
        """Return the detailed JSON of a single analysis view. The endpoint in SEED is
        typically: https://dev1.seed-platform.org/app/#/analyses/274/runs/14693.

        Args:
            analysis_id (int): ID of the analysis
            analysis_view_id (int): ID of the analysis view

        Returns:
            dict: Return the detailed results of a single analysis view
        """
        return self.client.get(
            None,
            required_pk=False,
            endpoint="analyses_views",
            url_args={"PK": analysis_id, "ANALYSIS_VIEW_PK": analysis_view_id},
            include_org_id_query_param=True,
        )

    def get_organization_access_level_tree(self) -> dict:
        """Retrieve the current organization's access level hierarchy, as seen from the
        connected user's own access level instance downward.

        Returns:
            dict: {"access_level_names": [...], "access_level_tree": [{"id": ..., "name": ...,
                "organization": ..., "path": {...}, "children": [...]}]}
        """
        return self.client.get(
            None,
            required_pk=False,
            endpoint="organizations_access_level_tree",
            url_args={"PK": self.client.org_id},
            include_org_id_query_param=True,
        )

    def get_organization_access_level_descendant_tree(self) -> dict:
        """Return the part of the accountability hierarchy at and below the connected user's own instance.

        ``access_level_names`` starts at the user's own level and ends at the deepest
        level that has instances below the user, so its first name is the organization's
        first level name only for a user at the root instance. Such a user sees the whole
        hierarchy; any other user sees only their branch of it.

        Returns:
            dict: {"access_level_names": ["Installation", "Site"], "access_level_tree": [{"id": ..., "name": ...,
                "path": {...}, "children": [...]}]}
        """
        return self.client.get(
            None,
            required_pk=False,
            endpoint="organizations_access_level_descendant_tree",
            url_args={"PK": self.client.org_id},
            data_name="all",
        )

    @staticmethod
    def _flatten_access_level_tree(nodes: list[dict]) -> list[dict]:
        """Return every accountability-hierarchy node in depth-first order."""
        flattened: list[dict] = []
        for node in nodes:
            flattened.append(node)
            children = node.get("children") or []
            if children:
                flattened.extend(SeedClient._flatten_access_level_tree(children))
        return flattened

    def find_organization_access_level_instance(self, level_name: str, instance_name: str) -> dict:
        """Resolve one accountability-hierarchy instance by level and exact name.

        Matching is case-insensitive and uses the node's full ``path`` so the same
        display name can be distinguished when it appears at different hierarchy levels.

        Args:
            level_name: Accountability-hierarchy level, such as ``Partner Name``.
            instance_name: Exact instance name, such as ``Arvada, CO``.

        Returns:
            The matching access-level instance, including its id, path, and children.

        Raises:
            SEEDError: If the level is unknown or the lookup is missing/ambiguous.
        """
        level_name = level_name.strip()
        instance_name = instance_name.strip()
        if not level_name or not instance_name:
            raise SEEDError("level_name and instance_name are required")

        tree = self.get_organization_access_level_tree()
        access_level_names = tree.get("access_level_names") or []
        canonical_level = next(
            (name for name in access_level_names if str(name).casefold() == level_name.casefold()),
            None,
        )
        if canonical_level is None:
            raise SEEDError(f"Unknown accountability-hierarchy level {level_name!r}; available levels: {access_level_names}")

        matches = []
        for node in self._flatten_access_level_tree(tree.get("access_level_tree") or []):
            path = node.get("path") or {}
            value = path.get(canonical_level)
            if value is not None and str(value).casefold() == instance_name.casefold():
                matches.append(node)

        if not matches:
            raise SEEDError(f"No accountability-hierarchy instance named {instance_name!r} was found at level {canonical_level!r}")
        if len(matches) > 1:
            ids = [match.get("id") for match in matches]
            raise SEEDError(
                f"Accountability-hierarchy lookup for {canonical_level!r}={instance_name!r} was ambiguous; matching instance ids: {ids}"
            )
        return matches[0]

    def get_properties_by_accountability_hierarchy(
        self,
        level_name: str,
        instance_name: str,
        criteria: dict | None = None,
        limit: int | None = None,
    ) -> dict:
        """List properties assigned to one accountability-hierarchy instance.

        SEED's property-list endpoint currently ignores an
        ``access_level_instance_id`` query parameter. This method therefore resolves
        the requested instance through the organization hierarchy, retrieves the
        property list, and filters rows against the resolved node's full path.
        """
        if limit is not None and limit <= 0:
            raise ValueError("limit must be greater than 0")

        instance = self.find_organization_access_level_instance(level_name, instance_name)
        path = instance.get("path") or {}
        properties = self.get_properties_by_criteria(criteria=criteria)
        matches = [
            row for row in properties if all(str(row.get(level, "")).casefold() == str(value).casefold() for level, value in path.items())
        ]
        selected = matches if limit is None else matches[:limit]
        return {
            "access_level_instance": instance,
            "path": path,
            "total_count": len(matches),
            "count": len(selected),
            "properties": selected,
        }

    def get_organization_root_access_level_instance_id(self) -> int:
        """Return the organization's root (top-most) access level instance id.

        This is the value most callers should pass as `access_level_instance_id` to
        create_analysis when they have not been assigned a narrower access level, since it
        places no hierarchy restriction on the resulting Analysis.

        Returns:
            int: id of the organization's root AccessLevelInstance
        """
        tree = self.get_organization_access_level_tree()
        access_level_tree = tree.get("access_level_tree") or []
        if not access_level_tree:
            raise SEEDError("Could not determine the organization's root access level instance id; access_level_tree was empty")
        return access_level_tree[0]["id"]

    def list_analyses(self, include_views: bool = True) -> dict:
        """List all analyses that have been created (or run) in the current organization.

        Args:
            include_views (bool, optional): if True, also return each analysis's
                AnalysisPropertyViews and their output files. Defaults to True.

        Returns:
            dict: {"status": "success", "analyses": [...]} plus, when include_views is True,
                "views": [...] and "original_views": {...}. Each analysis includes its
                "id", "name", "service", "status", "configuration", and highlights.
        """
        return self.client.list(
            endpoint="analyses",
            data_name="all",
            include_views="true" if include_views else "false",
        )

    def retrieve_analysis(self, analysis_id: int) -> dict:
        """Retrieve a single analysis's details, including highlights and property view info.

        Args:
            analysis_id (int): ID of the analysis

        Returns:
            dict: {"status": "success", "analysis": {...}}. The nested "analysis" dict includes
                "id", "name", "service", "status" (human-readable), "configuration",
                "parsed_results", "number_of_analysis_property_views", "views", "cycles",
                and "highlights" (a list of {"name", "value"} summary rows).
        """
        return self.client.get(
            analysis_id,
            endpoint="analyses",
            data_name="all",
            include_org_id_query_param=True,
        )

    def create_analysis(
        self,
        name: str,
        service: str,
        property_view_ids: list[int],
        configuration: dict | None = None,
        access_level_instance_id: int | None = None,
        start_analysis: bool = False,
    ) -> dict:
        """Create a new Analysis for one or more properties, optionally starting it immediately.

        Use pyseed.analyses.build_*_configuration() helpers (e.g. build_better_configuration,
        build_eui_configuration) to build a valid `configuration` dict for `service`, and
        pyseed.analyses.describe_analysis_service(service) to see what each service does, what
        it requires, and what its results look like.

        Args:
            name (str): a human-readable name for this analysis run.
            service (str): one of pyseed.analyses.ANALYSIS_SERVICES, e.g. "BETTER", "EUI", "CO2",
                "EEEJ", "BSyncr", "Element Statistics", "Building Upgrade Recommendation",
                "HVAC Metrics".
            property_view_ids (list[int]): property view ids to include in the analysis. Must be
                non-empty.
            configuration (dict, optional): service-specific configuration. Defaults to {}, which
                is only valid for services with no required configuration (EEEJ, Element
                Statistics, HVAC Metrics without a floor_area_column).
            access_level_instance_id (int, optional): access level instance to create the analysis
                under. Defaults to the organization's root access level instance (see
                get_organization_root_access_level_instance_id) if not supplied.
            start_analysis (bool, optional): if True, start running the analysis immediately after
                creation. Defaults to False (create in "Ready" status without starting).

        Returns:
            dict: {"status": "success", "progress_key": ..., "progress": {...}}. Use
                track_progress_result(progress_key) to poll status, and retrieve_analysis /
                list_analyses to fetch the created analysis id and later its results.
        """
        if service not in ANALYSIS_SERVICES:
            raise ValueError(f"service must be one of {ANALYSIS_SERVICES}, got {service!r}")
        if not property_view_ids:
            raise ValueError("property_view_ids must be a non-empty list")

        if access_level_instance_id is None:
            access_level_instance_id = self.get_organization_root_access_level_instance_id()

        payload = {
            "name": name,
            "service": service,
            "configuration": configuration or {},
            "property_view_ids": property_view_ids,
            "access_level_instance_id": access_level_instance_id,
        }

        extra_params = {"start_analysis": "true"} if start_analysis else {}
        return self.client.post(
            endpoint="analyses",
            data_name="all",
            json=payload,
            **extra_params,
        )

    def start_analysis(self, analysis_id: int) -> dict:
        """Start running a previously created ("Ready" status) analysis.

        Args:
            analysis_id (int): ID of the analysis to start

        Returns:
            dict: {"status": "success", "progress_key": ..., "progress": {...}}
        """
        return self.client.post("analyses_start_pk", url_args={"PK": analysis_id}, data_name="all")

    def stop_analysis(self, analysis_id: int) -> dict:
        """Stop a currently running (or queued) analysis.

        Args:
            analysis_id (int): ID of the analysis to stop

        Returns:
            dict: {"status": "success"}
        """
        return self.client.post("analyses_stop_pk", url_args={"PK": analysis_id}, data_name="all")

    def delete_analysis(self, analysis_id: int) -> dict:
        """Permanently delete an analysis and its results. This cannot be undone.

        Args:
            analysis_id (int): ID of the analysis to delete

        Returns:
            dict: {"status": "success"}
        """
        return self.client.delete(
            analysis_id,
            endpoint="analyses",
            data_name="all",
        )

    def verify_better_token(self, better_token: str) -> dict:
        """Check whether a BETTER Analysis API token is valid, without creating an analysis.

        Args:
            better_token (str): the BETTER API token to validate (see organization settings).

        Returns:
            dict: {"token": ..., "validity": bool}
        """
        return self.client.list(
            endpoint="analyses_verify_better_token",
            data_name="all",
            better_token=better_token,
        )

    def get_cross_cycle_data(self, property_view_id: int) -> dict:
        """Retrieve the cross cycle data for a property. This is the data that
        is shared across all the cycles used to populate a property's cross
        cycle view.

        Args:
            property_view_id (int): Property view id

        Returns:
            dict: Cross cycle data for the property view
        """
        return self.client.get(
            None,
            required_pk=False,
            endpoint="properties_cross_cycle_data",
            url_args={"PK": property_view_id},
            include_org_id_query_param=True,
        )

    def update_organizations_access_level_names(self, access_level_names: list[str]) -> list:
        return self.client.post(
            endpoint="update_org_access_level_names",
            json={"access_level_names": access_level_names},
            url_args={"PK": self.client.org_id},
        )

    def add_access_level_instance(self, parent_id: int, name: str) -> dict:
        """Add one instance to the accountability hierarchy, under an existing instance.

        Wraps SEED's ``POST /api/v3/organizations/{id}/access_levels/add_instance/``. The
        parent must be above the deepest named level. Newer SEED versions reject a name
        that a sibling already has; older ones create a second instance with it.

        Args:
            parent_id (int): ID of the access level instance to add the new one under.
            name (str): Name of the new instance.

        Returns:
            dict: the whole hierarchy after the change, shaped like
                ``get_organization_access_level_tree``.

        Raises:
            ValueError: If the name is blank.
        """
        if not str(name).strip():
            raise ValueError("name must not be blank")

        return self.client.post(
            endpoint="organizations_access_level_add_instance",
            data_name="all",
            json={"parent_id": int(parent_id), "name": name},
            url_args={"PK": self.client.org_id},
        )

    def rename_access_level_instance(self, access_level_instance_id: int, name: str) -> dict:
        """Rename one instance of the accountability hierarchy.

        Wraps SEED's ``PUT /api/v3/organizations/{id}/access_levels/{instance id}/edit_instance/``.
        SEED rewrites the ``path`` of the instance and every instance below it. Inventory
        files match instances by their exact names, so files written with the old name
        stop matching. In particular, the root instance's name must be the value of the
        first level's column in inventory files that carry hierarchy columns.

        Args:
            access_level_instance_id (int): ID of the instance to rename.
            name (str): New name.

        Returns:
            dict: {"status": "success"}

        Raises:
            ValueError: If the name is blank.
        """
        if not str(name).strip():
            raise ValueError("name must not be blank")

        return self.client.put(
            None,
            required_pk=False,
            endpoint="organizations_access_level_edit_instance",
            data_name="all",
            json={"name": name},
            url_args={"ORG_ID": self.client.org_id, "PK": int(access_level_instance_id)},
        )

    def update_organizations_access_level_instances(self, file: str | Path):
        # upload file
        with open(file, "rb") as f:
            response = self.client.put(
                None,
                required_pk=False,
                url_args={"PK": self.client.org_id},
                endpoint="upload_org_access_level_instances_file",
                files={
                    "file": (
                        Path(file).name,
                        f,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    ),
                },
            )

        if not response["success"]:
            raise ValueError("could not upload access level instances")

        # start saving  the file
        response = self.client.post(
            endpoint="start_org_access_level_instances_file_save",
            url_args={"PK": self.client.org_id},
            json={"filename": response["tempfile"]},
        )
        progress_key = response.get("progress_key", None)

        # wait until save is complete
        result = self.track_progress_result(progress_key)

        return result
