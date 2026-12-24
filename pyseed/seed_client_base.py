"""
copyright (c) 2016 Earth Advantage. All rights reserved.
..codeauthor::Paul Munday <paul@paulmunday.net>

Functionality for interacting with the SEED API.

This should be considered a private API.

Use the classes and functions from gbr/common/data/seedrecords.py and
gbr/common/api.py for general use.

N.B. Only a Read Only client (with public methods) is supplied.
This is a deliberate design decision. There is no general purpose client that
can write to the db, this ensures caching is transparent and always valid.

You *must* always use the class corresponding to the relevant model, i.e.,
one that inherits from SEEDRecord to be able to write to the db.
You *should* generally this for reading too, in order to get the benefits of
caching.

"""

import inspect
import re
from urllib.parse import unquote

import requests

from pyseed.apibase import JSONAPI, OAuthMixin, UserAuthMixin, add_pk
from pyseed.exceptions import SEEDError

# Constants (Should end with a slash)
URLS = {
    "v3": {
        "column_list_profiles": "/api/v3/column_list_profiles/",
        "column_mapping_profiles": "/api/v3/column_mapping_profiles/",
        "column_mapping_profiles_filter": "/api/v3/column_mapping_profiles/filter/",
        "columns": "/api/v3/columns/",
        "columns_update_multiple": "/api/v3/columns/update_multiple/",
        "cycles": "/api/v3/cycles/",
        "datasets": "/api/v3/datasets/",
        "elements": "/api/v3/elements/",
        "elements_bulk": "/api/v3/elements/bulk/",
        "gbr_properties": "/api/v3/gbr_properties/",
        "analyses": "/api/v3/analyses/",
        "green_assessment": "/api/v3/green_assessments/",
        "green_assessment_property": "/api/v3/green_assessment_properties/",
        "green_assessment_url": "/api/v3/green_assessment_urls/",
        "import_files": "/api/v3/import_files/",
        "import_files_reuse_inventory_file_for_meters": "/api/v3/import_files/reuse_inventory_file_for_meters/",
        "labels": "/api/v3/labels/",
        "labels_property": "/api/v3/labels_property/",
        "labels_taxlot": "/api/v3/labels_taxlot/",
        "properties_column_summary": "/api/v4/properties/column_summary/",
        "organizations": "/api/v3/organizations/",
        "portfolio_manager_report": "/api/v3/portfolio_manager/report/",
        "portfolio_manager_report_templates": "/api/v3/portfolio_manager/template_list/",
        "properties": "/api/v3/properties/",
        "properties_labels": "/api/v3/properties/labels/",
        "properties_search": "/api/v3/properties/search/",
        "properties_filter": "/api/v3/properties/filter/",
        "properties_filter_by_cycle": "/api/v3/properties/filter_by_cycle/",
        "property_views": "/api/v3/property_views/",
        "taxlots": "/api/v3/taxlots/",
        "uniformat": "/api/v3/uniformat/",
        "upload": "/api/v3/upload/",
        "users": "/api/v3/users/",
        "valid_meter_types_and_units": "/api/v3/properties/valid_meter_types_and_units/",
        # No versioning endpoints
        "version": "/api/version/",
        # POSTs with replaceable keys
        "analyses_start_pk": "/api/v3/analyses/PK/start/",
        "analyses_stop_pk": "/api/v3/analyses/PK/stop/",
        "import_files_check_meters_tab_exists_pk": "/api/v3/import_files/PK/check_meters_tab_exists/",
        "import_files_start_map_data_pk": "/api/v3/import_files/PK/map/",
        "import_files_start_matching_pk": "/api/v3/import_files/PK/start_system_matching_and_geocoding/",
        "import_files_start_save_data_pk": "/api/v3/import_files/PK/start_save_data/",
        "org_column_mapping_import_file": "/api/v3/organizations/ORG_ID/column_mappings/",
        "portfolio_manager_property_download": "/api/v3/portfolio_manager/PK/download/",
        "portfolio_manager_meter_download": "/api/v3/portfolio_manager/meter_download/",
        "update_org_access_level_names": "/api/v3/organizations/PK/access_levels/access_level_names/",
        "start_org_access_level_instances_file_save": "/api/v3/organizations/PK/access_levels/start_save_data/",
        "organizations_access_level_add_instance": "/api/v3/organizations/PK/access_levels/add_instance/",
        # PUTs with replaceable keys:
        "column_list_profiles_pk_show_populated": "/api/v3/column_list_profiles/PK/show_populated/",
        "organizations_access_level_edit_instance": "/api/v3/organizations/ORG_ID/access_levels/PK/edit_instance/",
        "organizations_save_settings": "/api/v3/organizations/PK/save_settings/",
        "properties_update_with_buildingsync": "/api/v3/properties/PK/update_with_building_sync/",
        "properties_upload_inventory_document": "/api/v3/properties/PK/upload_inventory_document",
        "property_update_with_espm": "/api/v3/properties/PK/update_with_espm/",
        "upload_org_access_level_instances_file": "/api/v3/organizations/PK/access_levels/importer/",
        # GETs with replaceable keys
        "analyses_views": "/api/v3/analyses/PK/views/ANALYSIS_VIEW_PK/",
        "analyses_views_list": "/api/v3/analyses/PK/views/",
        "analyses_progress_key_pk": "/api/v3/analyses/PK/progress_key/",
        "analyses_verify_better_token": "/api/v3/analyses/verify_better_token/",
        "organizations_access_level_tree": "/api/v3/organizations/PK/access_levels/tree/",
        "organizations_access_level_descendant_tree": "/api/v3/organizations/PK/access_levels/descendant_tree/",
        "organizations_matching_criteria_columns": "/api/v3/organizations/PK/matching_criteria_columns/",
        "elements_detail": "/api/v3/elements/ELEMENT_ID/",
        "audit_template_building_xml": "/api/v3/audit_template/PK/get_building_xml",
        "audit_template_submission": "/api/v3/audit_template/PK/get_submission",
        "import_files_matching_results": "/api/v3/import_files/PK/matching_and_geocoding_results/",
        "properties_cross_cycle_data": "/api/v3/properties/PK/links/",
        "progress": "/api/v3/progress/PROGRESS_KEY/",
        "properties_analyses": "/api/v3/properties/PK/analyses/",
        "properties_meter_usage": "/api/v3/properties/PK/meter_usage/",
        "properties_meters": "/api/v3/properties/PK/meters/",
        "properties_elements": "/api/v3/properties/PK/elements/",
        # GET & POST with replaceable keys
        "properties_meters_reading": "/api/v3/properties/PK/meters/METER_PK/readings/",
        # DELETES with replaceable keys
        "delete_inventory": "/api/v3/organizations/ORG_ID/inventory/",
        "benchmark_data_site_eui": "/api/v3/benchmark_data/site_eui/",
    },
}


# Private Classes and Functions
def _get_urls(base_url, url_map=None, version=None):
    """Populate URL"""
    version = version if version else "v3"
    if not url_map:
        url_map = URLS[version]
    return {key: "{}/{}".format(base_url.rstrip("/"), val.lstrip("/")) for key, val in url_map.items()}


def _set_default(obj, key, val, required=True):
    """
    Sets val to obj.key if val is None and obj.key is set.
    Raises Attribute error is neither are set and required is True.

    :returns: val
    """
    if not val:
        val = getattr(obj, key, None)
    if not val and required:
        msg = f"{key} is not set"
        raise AttributeError(msg)
    return val


# [scheme://]authority, then the path, then any query and fragment
_URL_PARTS = re.compile(r"((?:[A-Za-z][A-Za-z0-9+.-]*://)?[^/?#]*)([^?#]*)(.*)", re.DOTALL)


class _URLArgError(ValueError):
    """A url_args value that would change the structure of the URL path"""


def _url_segment(key, value):
    """Return value as one path segment, refusing one that would not stay one segment"""
    segment = str(value)
    # "%3F" and "%23" stay inside their segment, and get_element sends ids that way
    decoded = unquote(segment)
    if any(char in "?#" or not char.isprintable() for char in segment) or decoded in ("", ".", "..") or "/" in decoded or "\\" in segment:
        raise _URLArgError(f"Invalid url_args value for {key}: it must be a single URL path segment")
    return segment


def _replace_url_args(url, url_args):
    """Replace whole segments of the URL path that match a key in url_args with its value"""
    if not url_args:
        return url
    values = {key: _url_segment(key, value) for key, value in url_args.items()}
    _, base, path, rest, *_ = _URL_PARTS.split(url)
    return base + "/".join(values.get(segment, segment) if segment else "" for segment in path.split("/")) + rest


class SEEDBaseClient(JSONAPI):
    """Interact with SEED API.

    Raises a SEEDError on an API Error. No further logging or error
    handling is done. This the responsibility of the caller.

    This should never be used directly, instead inherit from
    one of the SEED Read or ReadWrite classes with mixins.

    Note subclasses of these should not themselves be inherited from due
    to the way error handling works, this should not be needed, other classes
    can inherit from them directly and overwrite methods/use mixins as
    appropriate.

    endpoint refers to the endpoint name. This allows you to call an
    endpoint without having to know the full url.

    Endpoint names are set in config, and can be accessed as self.endpoints.

    data_name is set as an attribute on the view called.
    This constrains the actual response data.
    If not set it is derived from the url (typically it's the view name).
    In either case 'data' is used as a fallback, then detail.

    This is an annoyance, but SEED adds an unnecessary 'status'
    to its return values to indicate success/failure rather than
    using status codes (though some endpoints also do this) and returning
    the result directly.

    :param org_id: organization id of org owning records
    :type org_id: int
    :param username: username (email) of user who can access records
    :type username: string (email address)
    :param api_key: api_key of use who can access records
    :type api_key: string
    :param endpoint: seed endpoint e.g., properties for /api/v3/properties/
    :type endpoint: string
    :param data_name: name of json key in api results containing data
                      not always needed
    :type data_name: string (result are json keys: 'status', data_name)
    :param config: config object
    :type config: gbr.common.config.GBRConfig
    :param config_urls_key: key for urls in config object (default urls)
    :type config_urls_key: str
    """

    def __init__(
        self,
        org_id,
        username=None,
        password=None,
        access_token=None,
        endpoint=None,
        data_name=None,
        use_ssl=None,
        base_url=None,
        port=None,
        url_map=None,
        version=None,
        **kwargs,
    ):
        use_ssl = use_ssl if use_ssl is not None else True
        super().__init__(username=username, password=password, use_ssl=use_ssl, use_auth=True, access_token=access_token, **kwargs)
        self.org_id = org_id
        self.token = access_token
        # prevent overriding if set in subclass as class attr
        if not getattr(self, "endpoint", None):
            self.endpoint = endpoint
        if not getattr(self, "data_name", None):
            self.data_name = data_name
        if not getattr(self, "base_url", None):
            self.base_url = base_url if base_url else "localhost"
        if not getattr(self, "port", None):
            self.port = port if port else None
        if self.port:
            self.base_url = f"{self.base_url}:{self.port}"
        if not self.base_url.endswith("/"):
            self.base_url = self.base_url + "/"
        self.username = username
        self.urls = _get_urls(self.base_url, url_map=url_map, version=version)
        self.endpoints = self.urls.keys()

    def _get_endpoint_url(self, endpoint):
        """Resolve a registered endpoint name or use an explicit URL."""
        return endpoint if endpoint.startswith(("http://", "https://")) else self.urls[endpoint]

    def _check_response(self, response, *args, **kwargs):
        """Verify we have got a response without any errors.

        *Never* call this directly in your methods,
        *Always use self._get() etc., otherwise errors will not
        be reported correctly.
        """
        error = False
        error_msg = "Unknown error from SEED API"

        # grab the response content type to determine json, spreadsheet, or text
        response_content_types = response.headers.get("Content-Type", [])

        # OK, Created, Accepted, No-Content
        if response.status_code not in [200, 201, 202, 204]:
            error = True
            error_msg = f"SEED returned status code: {response.status_code}"
        # SEED adds a status key to the response to indicate success/error
        # This is superfluous as status codes should be used to indicate an
        # error, but they are not always set correctly.
        elif response.status_code == 204:
            # there will not be response content with a 204
            error = False
        elif "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" in response_content_types:
            # spreadsheet response
            error = False
        elif "application/pdf" in response_content_types:
            # PDF report response
            error = False
        elif "application/json" not in response_content_types:
            # get as text
            if not response.content:
                error = True
        elif isinstance(response.json(), dict):
            status_field = response.json().get("status", None)
            has_progress_key = "progress_key" in response.json()
            if status_field:
                if has_progress_key:
                    # For the delete cycles, the data returned have a status and a progress_key,
                    # but no progress_data. In lieu of updating SEED, this check is added
                    # specifically for this case
                    error = status_field not in ["not-started", "success", "parsing", "running"]
                elif status_field == "error":
                    error = True
                elif status_field == "success":
                    # continue
                    error = False
            elif "success" in response.json():
                success_flag = response.json().get("success", None)
                # For file uploads the response key is 'success'
                error = not success_flag
            elif "progress_data" in response.json():
                # this is a system matching response, which is okay. return the success flag of this
                status_flag = response.json()["progress_data"].get("status", None)
                error = status_flag not in ["not-started", "success", "parsing"]
            # check if the first element is a list and the key is a castable ID
            elif len(response.json()) > 0:
                error_state = True
                # get the first key -- based on ruff, this is the way to do it.
                first_key = next(iter(response.json().keys()))
                # if the first
                if first_key in ["results", "readings", "data", "status", "id", "organizations", "sha", "users"]:
                    # In some cases there is not a 'status' field, so check if there are
                    # any other keys in the response that depict a success:
                    # readings - this comes from meters
                    # data - lots of responses just return the data flag
                    # status - sometimes the status comes back as complete
                    # id - For some object creates, the response is simply the object back in JSON format with an ID field.
                    # organizations - this is the only key when returning the list of orgs
                    # sha - When parsing the version of SEED
                    error_state = False
                else:
                    # In the cross cycle readings, the data are returned as a dict of lists, where the key should be cycle ID
                    try:
                        int(first_key)
                    except ValueError:
                        error_state = True

                    error_state = False

                error = error_state

        elif not isinstance(response.json(), list):
            error = True

        if error:
            if response.content:
                try:
                    if getattr(response.json(), "get", None):
                        error_msg = response.json().get("message", f"Unknown SEED Error {response.status_code}: {response.json()}")
                    else:
                        error_msg = f"Unknown SEED Error {response.status_code}: {response.json()}"
                except ValueError:
                    error_msg = "Unknown SEED Error: No response returned"
            if args:
                kwargs["args"] = args
            self._raise_error(response, error_msg, stack_pos=1, **kwargs)

    def _get_result(self, response, data_name=None, **kwargs):
        """Extract result data from response. If no data_name is given, then this method
        tries to determine what the first element of the resulting JSON is which is then used as
        the base for the rest of the response. This is not always desired, so pass data_name='all' if
        you want to get the entire response back."""

        # grab the response content type to determine json, spreadsheet, or text
        response_content_types = response.headers.get("Content-Type", [])

        # pass through for spreadsheet (?)
        if "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" in response_content_types:
            return response.content
        if "application/json" not in response_content_types:
            return {"status": "success", "content": response.content}
        if not data_name:
            url = response.request.url
            # take the last part of the url unless it's a digit
            # in which case take the previous part
            durl = url.lstrip(self.base_url).rstrip("/").rsplit("/", 1)
            data_name = durl[0].rsplit("/", 2)[1] if durl[1].isdigit() else durl[1]
        # actual results should be under data_name or the fallbacks
        # handle a 204
        result = None
        result = {"status": "success"} if response.status_code == 204 else response.json()
        if result is None:
            error_msg = "No results returned"
            self._raise_error(response, error_msg, stack_pos=2, **kwargs)

        constrained_result = None
        if data_name != "all":
            for dname in [data_name, "data", "detail"]:
                try:
                    # allow a list to be valid (this is the case with labels)
                    if isinstance(result, dict):
                        constrained_result = result.get(dname)
                    if constrained_result is not None:
                        result = constrained_result
                        break
                except KeyError:
                    pass

        if result is None:
            error_msg = f"Could not find result using data_name {data_name}."
            self._raise_error(response, error_msg, stack_pos=2, **kwargs)

        return result

    def _raise_error(self, response, error_msg, stack_pos=0, *args, **kwargs):
        """
        Raise SEEDError on bad response.

        This method is intended for use only by self_get(), etc., and the methods
        called there. For most purposes you should raise SEEDError directly.

        This method uses the inspect module to derive the method name.
        stack_pos indicates where in the stack to find this: it corresponds
        to the depth of function calls.

        Thus, if the error occurs directly in the function calling _raise_error
        stack_pos=0, if that function is called by another function add 1 etc.
        Note technically *this* method (_raise_error) is at the bottom of the
        stack, but we add 1 to stack_pos so counting starts at the method
        that calls this one.


        :param response: response object
        :param error_msg: error message
        :param stack_pos: indicates depth of stack
        :type stack_pos: integer
        """
        status_code = response.status_code
        url = response.request.url
        verb = response.request.method
        # e.g., MyClass.method
        caller = f"{self.__class__.__name__}.{inspect.stack()[stack_pos + 1][3]}"
        if args:
            kwargs["args"] = args
        raise SEEDError(error_msg, url=url, caller=caller, verb=verb, status_code=status_code, **kwargs)

    def _set_params(self, params):
        """Add org_id"""
        params["organization_id"] = self.org_id
        return params


# SEEDClient Mixins, used to add CRUD Methods
# These subclass SEEDBaseClient because they rely on its methods


class CreateMixin(SEEDBaseClient):
    """Add _post methods"""

    def post(self, endpoint=None, data_name=None, **kwargs):
        """
        Post to SEED API (Create record)

        :param endpoint: endpoint name or full URL.
        :param data_name: key response data is stored under

        :returns: dict (from response.json()[data_name])
        """
        # for a post, if the user has sent some url args, then pop them for later
        # parsing.
        url_args = kwargs.pop("url_args", None)
        kwargs = self._set_params(kwargs)
        endpoint = _set_default(self, "endpoint", endpoint)
        data_name = _set_default(self, "data_name", data_name, required=False)
        if "/" not in endpoint and endpoint not in self.urls:
            raise ValueError(f"Unknown endpoint: {endpoint}")
        url = self._get_endpoint_url(endpoint)
        if not url.endswith("/"):
            url = url + "/"
        url = _replace_url_args(url, url_args)
        response = super()._post(url=url, **kwargs)
        self._check_response(response, **kwargs)
        return self._get_result(response, data_name=data_name, **kwargs)


class ReadMixin(SEEDBaseClient):
    """Add get &  list method"""

    def get(self, pk, endpoint=None, data_name=None, **kwargs):
        """
        Get a single record from SEED.

        :param endpoint: endpoint name or full URL.
        :param pk: primary key of record
        :param data_name: key response data is stored under

        :returns: dict (from response.json()[data_name])

        """
        url_args = kwargs.pop("url_args", None)
        org_id_qp = kwargs.pop("include_org_id_query_param", False)
        kwargs = self._set_params(kwargs)
        endpoint = _set_default(self, "endpoint", endpoint)
        data_name = _set_default(self, "data_name", data_name, required=False)
        url = add_pk(self._get_endpoint_url(endpoint), pk, required=kwargs.pop("required_pk", True), slash=True)
        url = _replace_url_args(url, url_args)
        if org_id_qp:
            url += f"?organization_id={self.org_id}"
        response = super()._get(url=url, **kwargs)
        self._check_response(response, **kwargs)
        return self._get_result(response, data_name=data_name, **kwargs)

    def list(self, endpoint=None, data_name=None, **kwargs):
        """
        Get all records from SEED.

        :param endpoint: endpoint name or full URL.
        :param data_name: key response data is stored under

        :returns: dict (from response.json()[data_name])
        """
        url_args = kwargs.pop("url_args", None)
        kwargs = self._set_params(kwargs)
        endpoint = _set_default(self, "endpoint", endpoint)
        data_name = _set_default(self, "data_name", data_name, required=False)
        url = self._get_endpoint_url(endpoint)
        if not url.endswith("/"):
            url = url + "/"
        url = _replace_url_args(url, url_args)
        response = super()._get(url=url, **kwargs)
        self._check_response(response, **kwargs)
        return self._get_result(response, data_name=data_name, **kwargs)


class UpdateMixin(SEEDBaseClient):
    """Add _put & _patch methods"""

    def put(self, pk, endpoint=None, data_name=None, **kwargs):
        """
        Update a record via PUT.

        :param pk: key to put to
        :param endpoint: endpoint name or full URL.
        :param data_name: key response data is stored under

        :returns: dict (from response.json()[data_name])
        """
        url_args = kwargs.pop("url_args", None)
        kwargs = self._set_params(kwargs)
        endpoint = _set_default(self, "endpoint", endpoint)
        data_name = _set_default(self, "data_name", data_name, required=False)
        url = add_pk(self._get_endpoint_url(endpoint), pk, required=kwargs.pop("required_pk", True), slash=True)
        url = _replace_url_args(url, url_args)

        response = super()._put(url=url, **kwargs)
        self._check_response(response, **kwargs)
        return self._get_result(response, data_name=data_name, **kwargs)

    def patch(self, pk, endpoint=None, data_name=None, **kwargs):
        """
        Update a record via PATCH.

        :param endpoint: endpoint name or full URL.
        :param pk: key to put to
        :param data_name: key response data is stored under

        :returns: dict (from response.json()[data_name])
        """
        url_args = kwargs.pop("url_args", None)
        kwargs = self._set_params(kwargs)
        endpoint = _set_default(self, "endpoint", endpoint)
        data_name = _set_default(self, "data_name", data_name, required=False)
        url = add_pk(self._get_endpoint_url(endpoint), pk, required=kwargs.pop("required_pk", True), slash=True)
        url = _replace_url_args(url, url_args)
        response = super()._patch(url=url, **kwargs)
        self._check_response(response, **kwargs)
        return self._get_result(response, data_name=data_name, **kwargs)


class DeleteMixin(SEEDBaseClient):
    """Add _delete methods"""

    def delete(self, pk, endpoint=None, data_name=None, **kwargs):
        """
        Delete a record in SEED

        :param endpoint: endpoint name or full URL.
        :param pk: key to put to
        :param data_name: key response data is stored under

        :returns: None
        """
        url_args = kwargs.pop("url_args", None)
        kwargs = self._set_params(kwargs)
        endpoint = _set_default(self, "endpoint", endpoint)
        data_name = _set_default(self, "data_name", data_name, required=False)
        url = add_pk(self._get_endpoint_url(endpoint), pk, required=kwargs.pop("required_pk", True), slash=True)
        url = _replace_url_args(url, url_args)
        response = super()._delete(url=url, **kwargs)
        # delete should return 204 and no content, unless it is a background task
        if response.status_code != requests.codes.no_content:
            self._check_response(response, **kwargs)
            return self._get_result(response, data_name=data_name, **kwargs)


class SEEDReadOnlyClient(ReadMixin, UserAuthMixin, SEEDBaseClient):
    """Read Only Client"""


class SEEDReadWriteClient(CreateMixin, ReadMixin, UpdateMixin, DeleteMixin, UserAuthMixin, SEEDBaseClient):
    """Client with full CRUD Methods"""


class SEEDOAuthReadOnlyClient(ReadMixin, OAuthMixin, SEEDBaseClient):
    """Read Ony Client"""


class SEEDOAuthReadWriteClient(CreateMixin, ReadMixin, UpdateMixin, DeleteMixin, OAuthMixin, SEEDBaseClient):
    """Client with full CRUD Methods"""
