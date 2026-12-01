from django.core.management.base import BaseCommand
from django.conf import settings
from django.db import connection
from tom_targets.models import Target
from custom_code.healpix_utils import create_candidates_from_targets
from custom_code.hooks import vet_or_post_error
from custom_code.templatetags.skymap_extras import get_preferred_localization
from custom_code.templatetags.target_extras import split_name
from tom_treasuremap.management.commands.report_pointings import get_active_nonlocalizedevents
from datetime import datetime, timedelta
import numpy as np
import logging

from slack_notifier.slack_notifier import SlackNotifier
from slack_notifier.slack_filters import DistanceLimitedSlackFilter
from slack_notifier.util import send_slack_gw, pick_slack_channel

logger = logging.getLogger(__name__)
new_format = logging.Formatter('[%(asctime)s] %(levelname)s : s%(message)s')
for handler in logger.handlers:
    handler.setFormatter(new_format)

slack_tns = DistanceLimitedSlackFilter(max_dist=40, token=settings.SLACK_TOKEN_TNS)
slack_tns50 = DistanceLimitedSlackFilter(max_dist=50, token=settings.SLACK_TOKEN_TNS50)
slack_ep = SlackNotifier(slack_channel="alerts-ep", token=settings.SLACK_TOKEN_EP)

ALERT_CANDIDATE = ('<{target_link}|{{target.name}}> falls in the {{credible_region:d}}% '
                   'localization region of <{nle_link}|{{nle.event_id}}>')

class Command(BaseCommand):

    help = 'Updates, merges, and adds targets from the tns_q3c table (maintained outside the TOM Toolkit)'

    def add_arguments(self, parser):
        parser.add_argument('--lookback-days-nle', help='Nonlocalized events are considered active for this many days',
                            type=float, default=7.)
        parser.add_argument('--lookback-days-obs', help='Associate transients whose first detection was within this '
                                                        'many days of the nonlocalized event',
                            type=float, default=3.)

    def handle(self, lookback_days_nle=7., lookback_days_obs=3., **kwargs):
        
        updated_targets_coords = Target.objects.raw(
            """
            --STEP 0: update coordinates and prefix of existing targets with TNS names
            UPDATE tom_targets_basetarget AS tt
            SET name=CONCAT(tns.name_prefix, tns.name), ra=tns.ra, dec=tns.declination, modified=NOW()
            FROM tns_q3c as tns
            WHERE (tt.name=CONCAT('AT', tns.name)
                   OR tt.name=CONCAT('SN', tns.name)
                   OR tt.name=CONCAT('TDE', tns.name)
                   OR tt.name=CONCAT('FRB', tns.name))
            AND (q3c_dist(tt.ra, tt.dec, tns.ra, tns.declination) > 0
                 OR tt.name != CONCAT(tns.name_prefix, tns.name))
            RETURNING tt.*;
            """
        )
        logger.info(f"Updated coordinates of {len(updated_targets_coords):d} targets to match the TNS.")

        logger.info('Crossmatching TNS with targets table. This will take several minutes.')
        with connection.cursor() as cursor:
            cursor.execute(
                """
                --STEP 1: crossmatch TNS transients with existing targets and store in tns_matches table
                CREATE TEMPORARY TABLE tns_matches AS
                SELECT target.id, target.name, t.tns_name, t.sep, t.ra, t.dec
                FROM tom_targets_basetarget AS target LEFT JOIN LATERAL (
                    SELECT CONCAT(tns.name_prefix, tns.name) AS tns_name,
                        q3c_dist(target.ra, target.dec, tns.ra, tns.declination) AS sep,
                        tns.ra,
                        tns.declination as dec
                    FROM tns_q3c AS tns
                    WHERE q3c_join(target.ra, target.dec, tns.ra, tns.declination, 2. / 3600) AND name_prefix != 'FRB'
                    ORDER BY sep, discoverydate, tns.name LIMIT 1 -- if there are duplicates in the TNS, use the earlier one
                ) AS t ON true
                WHERE t.tns_name IS NOT NULL;
                
                -- the top_tns_matches table tells you the target names and coordinates we are going to adopt
                CREATE TEMPORARY TABLE top_tns_matches AS
                SELECT DISTINCT ON (tns_name) *
                FROM tns_matches
                ORDER BY tns_name, name=tns_name desc, sep; -- prefer the one that already has the TNS name, if any
                
                -- after this, the tns_matches table tells you which targets need to be merged and deleted
                DELETE FROM tns_matches
                WHERE name IN (
                    SELECT name from top_tns_matches
                );
                """
            )

        updated_targets = Target.objects.raw(
            """
            --STEP 2: update existing non-TNS targets within 2" of a TNS transient to have the TNS name and coordinates
            UPDATE tom_targets_basetarget AS tt
            SET name=tm.tns_name, ra=tm.ra, dec=tm.dec, modified=NOW()
            FROM top_tns_matches AS tm
            WHERE tt.name=tm.name AND (tm.name != tm.tns_name OR sep > 0)
            RETURNING tt.*;
            """
        )
        logger.info(f"Updated {len(updated_targets):d} targets to match the TNS.")

        with connection.cursor() as cursor:
            cursor.execute(
                """
                --STEP 2.5: save the existing non-TNS target name as an alias, unless it is a temporary "J" name
                INSERT INTO tom_targets_targetname (name, created, target_id, modified)
                SELECT tm.name, NOW(), tm.id, NOW()
                FROM top_tns_matches AS tm
                WHERE tm.name != tm.tns_name AND LEFT(tm.name, 1) != 'J'
                ON CONFLICT (name) DO NOTHING;

                --STEP 3: merge any other matches into the new target
                CREATE TEMPORARY TABLE targets_to_merge AS
                SELECT tm.id AS old_id, ttm.id AS new_id, tm.name AS old_name, ttm.name AS new_name
                FROM tns_matches as tm
                JOIN top_tns_matches AS ttm ON ttm.name=tm.tns_name;
                
                UPDATE candidates
                SET targetid=new_id
                FROM targets_to_merge
                WHERE targetid=old_id;
                
                UPDATE decam_candidates
                SET target_id=new_id
                FROM targets_to_merge
                WHERE target_id=old_id;
                
                UPDATE tom_dataproducts_dataproduct
                SET target_id=new_id
                FROM targets_to_merge
                WHERE target_id=old_id;
                
                UPDATE tom_dataproducts_reduceddatum
                SET target_id=new_id
                FROM targets_to_merge
                WHERE target_id=old_id;
                
                UPDATE tom_dataproducts_photometryreduceddatum
                SET target_id=new_id
                FROM targets_to_merge
                WHERE target_id=old_id;
                
                UPDATE tom_dataproducts_spectroscopyreduceddatum
                SET target_id=new_id
                FROM targets_to_merge
                WHERE target_id=old_id;
                
                UPDATE tom_dataproducts_astrometryreduceddatum
                SET target_id=new_id
                FROM targets_to_merge
                WHERE target_id=old_id;
                
                UPDATE tom_nonlocalizedevents_eventcandidate
                SET target_id=new_id
                FROM targets_to_merge
                WHERE target_id=old_id;
                
                UPDATE tom_observations_observationrecord
                SET target_id=new_id
                FROM targets_to_merge
                WHERE target_id=old_id;
                
                UPDATE tom_targets_targetextra
                SET target_id=new_id
                FROM targets_to_merge
                WHERE target_id=old_id
                AND NOT EXISTS (
                    SELECT 1 FROM tom_targets_targetextra
                    WHERE target_id=new_id AND key=key
                );

                DELETE FROM tom_targets_targetextra
                WHERE target_id IN (SELECT old_id FROM targets_to_merge);
                
                UPDATE tom_targets_targetlist_targets
                SET basetarget_id=new_id
                FROM targets_to_merge
                WHERE basetarget_id=old_id;
                
                UPDATE tom_targets_targetname
                SET target_id=new_id
                FROM targets_to_merge
                WHERE target_id=old_id;
                """
            )

        deleted_targets = Target.objects.raw(
            """
            DELETE FROM tom_targets_basetarget
            WHERE id IN (
                SELECT old_id FROM targets_to_merge
            )
            RETURNING *;
            """
        )
        with connection.cursor() as cursor:
            cursor.execute(
                """
                --STEP 3.5: save the name of the deleted target as an alias, unless it is a temporary "J" name
                INSERT INTO tom_targets_targetname (name, created, target_id, modified)
                SELECT old_name, NOW(), new_id, NOW()
                FROM targets_to_merge AS tm
                WHERE LEFT(old_name, 1) != 'J'
                ON CONFLICT (name) DO NOTHING;
                """
            )
        logger.info(f"Merged {len(deleted_targets):d} targets into TNS targets.")
        for target in deleted_targets:
            logger.info(f" - deleted target {target.name} during merge")

        new_targets = Target.objects.raw(
            """
            --STEP 4: add all other unmatched TNS transients to the targets table (removing duplicate names)
            INSERT INTO tom_targets_basetarget (name, type, created, modified, permissions, ra, dec, epoch, scheme,
                                                shared_by, shared_from)
            SELECT CONCAT(tns.name_prefix, tns.name), 'SIDEREAL', NOW(), NOW(), 'PUBLIC', tns.ra, tns.declination, 2000, '', '', ''
                FROM tns_q3c AS tns
                WHERE tns.name_prefix != 'FRB'
                AND tns.name != '2023hzc' AND tns.name != '2026pmf' -- skip duplicates in the TNS: AT2016jlf, AT2026pme
                -- skip existing names up front: ON CONFLICT alone still consumes a sequence value per row
                AND NOT EXISTS (
                    SELECT 1 FROM tom_targets_basetarget AS bt
                    WHERE bt.name = CONCAT(tns.name_prefix, tns.name)
                )
            ON CONFLICT (name) DO NOTHING
            RETURNING *;
            """
        )
        logger.info(f"Added {len(new_targets):d} new targets from the TNS.")

        for targets in [new_targets, updated_targets]:
            for target in targets:
                vet_or_post_error(target, created=True, tns_time_limit=np.inf, run_mpc=True, slack_client=slack_tns)
                slack_tns50.send_slack_message(target=target)

        for target in updated_targets_coords:
            vet_or_post_error(target, created=True, tns_time_limit=np.inf, run_mpc=True, slack_client=slack_tns)

        # automatically associate with nonlocalized events
        for nle in get_active_nonlocalizedevents(lookback_days=lookback_days_nle):
            seq = nle.sequences.last()
            localization = get_preferred_localization(nle)
            nle_time = datetime.strptime(seq.details['time'], '%Y-%m-%dT%H:%M:%S.%f%z')
            target_ids = []
            for targets in [new_targets, updated_targets, updated_targets_coords]:
                for target in targets:
                    first_det = target.photometryreduceddatum_set.filter(brightness__isnull=False
                                                                         ).order_by('timestamp').first()
                    if first_det and nle_time < first_det.timestamp < nle_time + timedelta(days=lookback_days_obs):
                        target_ids.append(target.id)
            candidates = create_candidates_from_targets(seq, target_ids=target_ids)
            for candidate in candidates:
                credible_region = candidate.credibleregions.get(localization=localization).smallest_percent
                candidate.target.tns_objname = split_name(candidate.target.name)['tns_objname']
                format_kwargs = {'nle': nle, 'target': candidate.target, 'credible_region': credible_region}
                if nle.event_type == nle.NonLocalizedEventType.GRAVITATIONAL_WAVE:
                    send_slack_gw(ALERT_CANDIDATE, format_kwargs, *pick_slack_channel(seq))
                elif nle.event_type == nle.NonLocalizedEventType.UNKNOWN:
                    body = ALERT_CANDIDATE.format(nle_link=settings.NLE_LINKS[0][0],
                                                  target_link=settings.TARGET_LINKS[0][0])
                    slack_ep.send_slack_message(text=body.format(**format_kwargs))

        logger.info(f'Finished ingesting TNS at {datetime.now()}')
