"""
DataService for Orcus Gate, the SkyPortal frontend/API for the Babamul (BOOM) broker.

Queries the candidates that passed one or more Orcus Gate filters since a start date, creates
(or matches) a Target for each, and ingests its Orcus Gate photometry. Save a query in the TOM
with "Days ago" set and run it from cron with `./manage.py rundataquery <query_id>` to ingest
new candidates on a schedule.

Requires the following configuration in settings.py:

    DATA_SERVICES = {
        'OrcusGate': {
            'api_key': 'your Orcus Gate API token',
            'base_url': 'https://orcusgate.org',  # optional
        },
    }
"""
import logging
import re

import requests
from astropy import units as u
from astropy.time import Time, TimezoneInfo
from django import forms
from tom_dataproducts.models import PhotometryReducedDatum
from tom_dataservices.dataservices import DataService, NotConfiguredError, QueryServiceError
from tom_dataservices.forms import BaseQueryForm
from tom_targets.models import Target

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 60
CONE_SEARCH_RADIUS_ARCSEC = 2.0
NUM_PER_PAGE = 500
DETECTION_THRESHOLD_SNR = 5.0  # as for Rubin and ZTF alerts
# Orcus Gate object IDs are survey IDs: LSST diaObjectIds (all digits) and ZTF object names
ORCUS_OBJ_ID_PATTERN = re.compile(r"^(\d{12,20}|ZTF\d{2}[a-z]{7})$")


class OrcusForm(BaseQueryForm):
    filter = forms.CharField(
        label="Filter(s)",
        help_text='Orcus Gate filter name or ID, e.g. "nearby_nuclear_transients" or 38. '
                  "Separate multiple filters with commas.",
    )
    days_ago = forms.FloatField(
        required=False,
        min_value=0.0,
        label="Days Ago",
        help_text="Candidates that passed the filter within this many days of when the query runs. "
                  "Use this for queries run on a schedule.",
    )
    start_date = forms.CharField(
        required=False,
        label="Start Date (UTC)",
        help_text="Candidates that passed the filter after this date, e.g. 2026-12-20 or "
                  "2026-12-20T06:00:00. Ignored if Days Ago is set.",
    )

    def clean_start_date(self):
        start_date = self.cleaned_data.get("start_date")
        if start_date:
            try:
                Time(start_date)
            except ValueError:
                raise forms.ValidationError(f"Could not parse the date {start_date}")
        return start_date

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("days_ago") is None and not cleaned_data.get("start_date"):
            raise forms.ValidationError("Please provide either Days Ago or a Start Date.")
        return cleaned_data


class OrcusDataService(DataService):
    name = "OrcusGate"
    verbose_name = "Orcus Gate"
    info_url = "https://orcusgate.org"
    service_notes = "Candidates that passed your Orcus Gate filters on the Babamul (BOOM) alert broker."

    @classmethod
    def urls(cls, **kwargs) -> dict:
        urls = super().urls()
        urls["base_url"] = cls.get_configuration("base_url", "https://orcusgate.org").rstrip("/")
        urls["api_url"] = f"{urls['base_url']}/api"
        return urls

    @classmethod
    def get_form_class(cls):
        return OrcusForm

    def build_headers(self, *args, **kwargs):
        api_key = self.get_credentials()
        if not api_key:
            raise NotConfiguredError(f"No api_key is configured for the {self.name} DataService.")
        return {"Authorization": f"token {api_key}"}

    def _get(self, path, params=None):
        """GET an Orcus Gate (SkyPortal) API endpoint and return the contents of its data key"""
        url = f"{self.get_urls('api_url')}/{path}"
        try:
            response = requests.get(
                url,
                params=params,
                headers=self.build_headers(),
                timeout=self.get_configuration("timeout", DEFAULT_TIMEOUT),
            )
            response.raise_for_status()
            payload = response.json()
        except requests.exceptions.RequestException as e:
            raise QueryServiceError(f"Error querying Orcus Gate: {e}")
        except ValueError:
            raise QueryServiceError(f"Orcus Gate returned a response that could not be parsed as JSON: {url}")
        if payload.get("status") != "success":
            raise QueryServiceError(f"Orcus Gate request to {url} failed: {payload.get('message')}")
        return payload["data"]

    def get_filter_ids(self, filters):
        """Convert a comma-separated string of Orcus Gate filter names and/or IDs to a list of IDs"""
        filter_ids = []
        all_filters = None
        for name in (f.strip() for f in str(filters).split(",")):
            if not name:
                continue
            if name.isdigit():
                filter_ids.append(name)
                continue
            if all_filters is None:
                all_filters = self._get("filters")
            matches = [str(f["id"]) for f in all_filters if f["name"] == name]
            if len(matches) != 1:
                problem = "No" if not matches else f"More than one ({', '.join(matches)})"
                raise QueryServiceError(
                    f"{problem} Orcus Gate filter named {name}. Please use the filter ID instead."
                )
            filter_ids += matches
        return filter_ids

    def build_query_parameters(self, parameters, **kwargs):
        if parameters.get("days_ago") is not None:
            start = Time.now() - parameters["days_ago"] * u.day
        else:
            start = Time(parameters["start_date"])
        self.query_parameters = {
            "filterIDs": ",".join(self.get_filter_ids(parameters["filter"])),
            "startDate": start.utc.isot,
        }
        return self.query_parameters

    def query_service(self, query_parameters, **kwargs):
        """All candidates matching the query, paging through the results"""
        params = dict(query_parameters, numPerPage=NUM_PER_PAGE, pageNumber=1)
        candidates = []
        while True:
            data = self._get("candidates", params)
            candidates += data["candidates"]
            if not data["candidates"] or len(candidates) >= data["totalMatches"]:
                break
            params["pageNumber"] += 1
            params["queryID"] = data["queryID"]  # page through the same cached query
        self.query_results = candidates
        return candidates

    def query_targets(self, query_parameters, **kwargs):
        self.target_results = []
        for candidate in self.query_service(query_parameters):
            orcus_id = str(candidate["id"])
            name = (candidate.get("tns_name") or "").replace(" ", "") or orcus_id  # "SN 2026ajoi" -> "SN2026ajoi"
            aliases = [orcus_id] + [obj["obj_id"] for obj in candidate.get("associated_objs") or []]
            self.target_results.append({
                "name": name,
                "ra": candidate["ra"],
                "dec": candidate["dec"],
                "orcus_id": orcus_id,  # not "id", which the TOM uses for the result index
                "filters": [f["filter"] for f in candidate.get("found_by") or []],
                "aliases": [a for a in dict.fromkeys(aliases) if a != name],
            })
        return self.target_results

    def create_target_from_query(self, target_result, **kwargs):
        """Return the existing Target at this position or with this name, otherwise a new (unsaved) Target"""
        existing = (
            Target.matches.match_cone_search(target_result["ra"], target_result["dec"], CONE_SEARCH_RADIUS_ARCSEC).first()
            or Target.matches.match_name(target_result["name"]).first()
        )
        if existing is not None:
            logger.info(f"Orcus Gate candidate {target_result['name']} matches existing target {existing.name}")
            return existing
        return Target(
            name=target_result["name"],
            type="SIDEREAL",
            ra=target_result["ra"],
            dec=target_result["dec"],
        )

    def build_query_parameters_from_target(self, target, **kwargs):
        """The target's names that are Orcus Gate object IDs"""
        names = [target.name] + list(target.aliases.values_list("name", flat=True))
        return {"obj_ids": [n for n in names if ORCUS_OBJ_ID_PATTERN.match(n)]}

    def query_photometry(self, query_parameters, **kwargs):
        photometry = []
        for obj_id in query_parameters.get("obj_ids", []):
            try:
                photometry += self._get(f"sources/{obj_id}/photometry", {"format": "mag", "magsys": "ab"})
            except QueryServiceError as e:  # e.g., an alias that Orcus Gate doesn't know about
                logger.warning(f"Could not get Orcus Gate photometry for {obj_id}: {e}")
        self.photometry_results = photometry
        return photometry

    def create_reduced_datums_from_query(self, target, data=None, data_type="photometry", **kwargs):
        """Save the Orcus Gate photometry points that we don't already have"""
        if data_type != "photometry" or not data:
            return []
        existing = set(
            PhotometryReducedDatum.objects.filter(target=target, source_name=self.name).values_list(
                "timestamp", "bandpass", "instrument", "brightness", "limit"
            )
        )
        reduced_datums = []
        for point in data:
            # Orcus Gate returns a mag for any positive flux, however insignificant (e.g. forced
            # photometry), so only points above the detection threshold count as detections
            detected = point.get("snr") is not None and point["snr"] >= DETECTION_THRESHOLD_SNR
            mag = point.get("mag") if detected else None
            limit = None if mag is not None else point.get("limiting_mag")
            if mag is None and limit is None:
                continue
            timestamp = Time(point["mjd"], format="mjd", scale="utc").to_datetime(TimezoneInfo())
            instrument = point.get("instrument_name") or ""
            key = (timestamp, point["filter"], instrument, mag, limit)
            if key in existing:
                continue
            reduced_datums.append(PhotometryReducedDatum(
                target=target,
                timestamp=timestamp,
                bandpass=point["filter"],
                instrument=instrument,
                brightness=mag,
                brightness_error=point.get("magerr") if mag is not None else None,
                limit=limit,
                unit="mag",
                source_name=self.name,
            ))
            existing.add(key)
        # one bulk insert instead of validating and saving each point (several queries per point);
        # ignore_conflicts skips points that are already stored from another source
        PhotometryReducedDatum.objects.bulk_create(reduced_datums, batch_size=1000, ignore_conflicts=True)
        logger.info(f"Added up to {len(reduced_datums)} new photometry points from Orcus Gate to {target.name}")
        return reduced_datums
