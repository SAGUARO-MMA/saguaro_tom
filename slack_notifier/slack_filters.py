"""
Custom filters (i.e., subclasses of SlackNotifier)
"""
import json
import logging
import re
from datetime import datetime, timedelta
from astropy.time import Time
import numpy as np

from .slack_notifier import SlackNotifier
from tom_targets.templatetags.targets_extras import deg_to_sexigesimal
from custom_code.templatetags.target_extras import split_name
from django.db.models import Q
from django.conf import settings

logger = logging.getLogger(__name__)

ALERT_LINKS = ' '.join([f'<{link}|{service}>' for link, service in settings.TARGET_LINKS])

class AntaresSlackFilter(SlackNotifier):

    def __init__(self, token=settings.SLACK_TOKEN_TNS):
        super().__init__(
            slack_channel = "alerts",
            token = token
        )

    def filter_alert_stream(self, target, created, telescope_stream = "ZTF"):
        target_extra = target.targetextra_set.filter(key='Host Galaxies').first()
        vs_matches = target.targetextra_set.filter(key__in=[
            "Gaia Match", "PS1 Match", "ASASSN Match"
        ])
        agn_matches = target.targetextra_set.filter(
            key__in=["QSO Match", "Associated AGN"]
        )

        has_vs_match = any(m.value != 'None' for m in vs_matches)
        has_agn_match = any(m is not None and m.value != 'None' for m in agn_matches) 

        peak = target.photometryreduceddatum_set.order_by('brightness').first()
        peak_mag = peak.brightness if peak else np.nan

        # want to ignore non-detections
        # And then also throw out anything with a low SNR before a day
        latest = target.photometryreduceddatum_set.filter(brightness__isnull=False).order_by('timestamp').last()
        if latest is None:
            # no detections to report on, don't send this message!
            return

        previous_detections = target.photometryreduceddatum_set.filter(
            Q(brightness__isnull = False) &
            Q(timestamp__lt = latest.timestamp-timedelta(1)) &
            Q(brightness_error__lt = 0.1)
        )
        new_alert = previous_detections.count() == 0

        if not new_alert:
            latest_det_mag = latest.brightness

            second_to_last_det = target.photometryreduceddatum_set.filter(
                timestamp__lt = latest.timestamp,
                brightness__isnull = False
            ).latest()
            second_to_last_det_mag = second_to_last_det.brightness

            delta_mag = abs(latest_det_mag - second_to_last_det_mag)
            delta_t = Time(latest.timestamp).mjd - Time(second_to_last_det.timestamp).mjd
            rise_rate = delta_mag/delta_t #mag/day

        if has_vs_match or has_agn_match:
            # don't send this message!
            return
        
        #Report all new objects
        #We create things with a lot of past detections so created != new_target
        if new_alert:
            base_str = f"First Detection of {target.name} in the {telescope_stream} alert stream."
        #if not new, look for rapidly rising
        elif rise_rate<-0.5: 
            base_str = f"Rapidly rising object {target.name} in the {telescope_stream} alert stream at {rise_rate:0.2f} mag/day"
        # Even if sparsely spaced, catch things that significantly change
        elif delta_mag < -0.5:
            base_str = f"Rapidly rising object {target.name} in the {telescope_stream} alert stream, changing by {delta_mag:1.2f} mag since last detection {delta_t:1.2f} days ago)"
        else:
            # don't send this message!
            return

        if len(target.names) > 1:
            base_str += f"\nAliases: {', '.join(target.names[1:])}"

        if np.isfinite(peak_mag):
            base_str += f"\nBrightest at {peak_mag:.1f} mag"

        # host info
        if target_extra.value != 'None':
            n = 0
            host_str = "\nThe three most likely host galaxies are:\n"
            for galaxy in json.loads(target_extra.value):
                if galaxy['Dist'] is None:
                    print_dist = "Unknown Dist."
                else:
                    print_dist = f"{galaxy['Dist']:.1f}"
                
                if galaxy['Offset'] is None:
                    print_offset = "Unknown Offset"
                else:
                    print_offset = f"{galaxy['Offset']:.3f}"
                    
                host_str += f"\t{n+1}. {print_offset}\" from {galaxy['ID']} ({galaxy['Source']}) at {print_dist} Mpc\n"
                n += 1
                if n > 2:
                    break
            base_str += host_str
        else:
            base_str += f"\nNo host galaxies are found in SAGUARO for {target.name}\n"

        base_str += "\n"
                
        # photometry info
        # TODO: Put some text in the slack message about the rise rate, etc.
        target.tns_objname = split_name(target.name)['tns_objname']
        base_str += ' ' + ALERT_LINKS.format(target=target) 
        return base_str
                
class NearbyNuclearSlackFilter(SlackNotifier):
    """
    Transients that are not classified as supernovae, are not associated with an AGN or a point
    source, are within max_offset arcsec of the center of a candidate host galaxy within max_dist Mpc,
    and were last detected within max_age_days (so that, e.g., old transients newly reported to the
    TNS don't alert)
    """

    def __init__(self, max_dist=1000., max_offset=1., max_age_days=14., token=settings.SLACK_TOKEN_TNS50):
        self.max_dist = max_dist
        self.max_offset = max_offset
        self.max_age_days = max_age_days
        super().__init__(
            slack_channel = "nearby-nuclear-transient-alerts",
            token = token,
        )

    @staticmethod
    def format_host(galaxy):
        """e.g. 'NGC 1 (GLADE+): 342 Mpc (spec-z), 0.30" offset, Pcc 0.010'"""
        dist = f'{galaxy["Dist"]:.0f} Mpc' if galaxy.get("Dist") is not None else 'unknown distance'
        if galaxy.get("z_type"):
            dist += f' ({galaxy["z_type"]})'
        offset = f'{galaxy["Offset"]:.2f}"' if galaxy.get("Offset") is not None else 'unknown'
        pcc = f'{galaxy["PCC"]:.3f}' if galaxy.get("PCC") is not None else 'unknown'
        return f'{galaxy.get("ID")} ({galaxy.get("Source") or "unknown catalog"}): {dist}, {offset} offset, Pcc {pcc}'

    def filter_alert_stream(self, target):
        extras = {te.key: te.value for te in target.targetextra_set.filter(key__in=[
            "Host Galaxies", "Associated AGN", "Gaia Match", "PS1 Match", "ASASSN Match", "Classification"
        ])}

        # classified as a supernova, either by its TNS name or its TNS classification (e.g., SN Ia, SLSN-I)
        if (split_name(target.name)["prefix"].strip() == "SN"
                or re.match(r"(SN|SLSN)\b", extras.get("Classification") or "")):
            return
        if extras.get("Associated AGN") and json.loads(extras["Associated AGN"]):
            return  # associated with an AGN
        if any(extras.get(key, "None") != "None" for key in ["Gaia Match", "PS1 Match", "ASASSN Match"]):
            return  # associated with a star/point source

        hosts = json.loads(extras.get("Host Galaxies") or "[]")  # already sorted by Pcc
        # the most probable host that is nearby and nuclear
        match = next((
            galaxy for galaxy in hosts
            if galaxy.get("Dist") is not None and galaxy["Dist"] <= self.max_dist
            and galaxy.get("Offset") is not None and galaxy["Offset"] <= self.max_offset
        ), None)
        if match is None:
            return

        latest = target.photometryreduceddatum_set.filter(brightness__isnull=False).order_by('timestamp').last()
        if latest is None:
            logger.info(f"Nearby nuclear transient alert skipped for {target.name}: no detections")
            return
        age_days = Time.now().mjd - Time(latest.timestamp).mjd
        if age_days > self.max_age_days:
            logger.info(f"Nearby nuclear transient alert skipped for {target.name}: "
                        f"latest detection was {age_days:.0f} days ago")
            return

        slack_alert = (
            f'Possible nearby nuclear transient {target.name}\n'
            f'RA, Dec = {target.ra:.5f}, {target.dec:+.5f} '
            f'({deg_to_sexigesimal(target.ra, "hms")} {deg_to_sexigesimal(target.dec, "dms")})\n'
            f'Matched with {match.get("ID")} ({match.get("Source") or "unknown catalog"}) at {match["Dist"]:.0f} Mpc. '
            'The most probable host galaxies are (up to 3):\n' + ''.join(
                f'  • {self.format_host(galaxy)}\n' for galaxy in hosts[:3]
            )
        )

        latest_time = Time(latest.timestamp)
        slack_alert += (
            f'Latest detection: {latest.brightness:.2f} mag in {latest.bandpass} '
            f'on {latest_time.utc.strftime("%Y-%m-%d %H:%M")} UTC (MJD {latest_time.mjd:.2f}), '
            f'{age_days:.1f} days ago'
            + (f', from {latest.source_name}' if latest.source_name else '') + '\n'
        )

        target.tns_objname = split_name(target.name)['tns_objname']
        slack_alert += ALERT_LINKS.format(target=target)
        return slack_alert


class DistanceLimitedSlackFilter(SlackNotifier):

    def __init__(self, max_dist, token=settings.SLACK_TOKEN_TNS):
        self.max_dist = max_dist
        super().__init__(
            slack_channel = ["alerts", "alerts-tns"],
            token = token,
        )
        
    def filter_alert_stream(self, target):
        target_extra = target.targetextra_set.filter(key='Host Galaxies').first()
        if target_extra is None:
            return
        for galaxy in json.loads(target_extra.value):
            if (any([galaxy['Source'].upper().startswith(cat) for cat in ['GLADE', 'GWGC', 'HECATE', 'NED']])
                    and galaxy['Dist'] is not None and galaxy['Dist'] <= self.max_dist):  # catalogs that have dist
                slack_alert = (f'{target.name} ({deg_to_sexigesimal(target.ra, "hms")} {deg_to_sexigesimal(target.dec, "dms")}) '
                               f'is {galaxy["Offset"]:.1f}" from galaxy {galaxy["ID"]} at {galaxy["Dist"]:.1f} Mpc.')
                break
        else:
            return

        # if there was nearby host galaxy found, calculate the absolute magnitude at discovery
        first_det = target.photometryreduceddatum_set.filter(brightness__isnull=False).order_by('timestamp').first()
        if first_det:
            time_fdet = (datetime.now(tz=first_det.timestamp.tzinfo) - first_det.timestamp).total_seconds() / 3600. / 24.
            absmag = first_det.brightness - 5. * (np.log10(galaxy["Dist"]) + 5.)
            slack_alert += (f' If this is the host, the transient was detected {time_fdet:.1f} days ago at '
                            f'an absolute magnitude of {absmag:.1f} mag in {first_det.bandpass}.')

            # if there was a nondetection, calculate the rise rate
            last_nondet = target.photometryreduceddatum_set.filter(
                brightness__isnull=True, timestamp__lt=first_det.timestamp).order_by('timestamp').last()
            if last_nondet:
                time_lnondet = (first_det.timestamp - last_nondet.timestamp).total_seconds() / 3600. / 24.
                dmag_lnondet = (last_nondet.limit - first_det.brightness) / time_lnondet
                slack_alert += f' The last nondetection was {time_lnondet:.1f} days before detection,'
                if dmag_lnondet > 0:
                    slack_alert += f' during which time it rose &gt;{dmag_lnondet:.1f} mag/day.'
                else:
                    slack_alert += ' but it does not constrain the rise rate.'
            else:
                slack_alert += ' No nondetection was reported.'
        target.tns_objname = split_name(target.name)['tns_objname']
        slack_alert += ' ' + ALERT_LINKS.format(target=target)
        return slack_alert
