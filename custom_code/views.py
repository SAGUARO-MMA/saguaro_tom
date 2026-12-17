import logging
from functools import reduce
from operator import or_

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Count, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.urls import reverse, reverse_lazy
from django.utils.html import format_html_join
from django.http import HttpResponse, HttpResponseRedirect, StreamingHttpResponse
from django.views.generic.base import RedirectView, View
from django.views.generic.edit import TemplateResponseMixin, FormMixin, ProcessFormView
from django_filters.views import FilterView
from django.shortcuts import redirect, render, get_object_or_404
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from guardian.mixins import PermissionListMixin
from guardian.shortcuts import assign_perm, remove_perm, get_groups_with_perms

from tom_targets.groups import add_selected_to_grouping, remove_selected_from_grouping
from tom_targets.models import Target, TargetList
from tom_targets.permissions import targets_for_user
from tom_dataproducts.models import PhotometryReducedDatum, SpectroscopyReducedDatum
from tom_targets.views import TargetNameSearchView as OldTargetNameSearchView, TargetListView as OldTargetListView
from tom_observations.views import ObservationCreateView as OldObservationCreateView
from tom_nonlocalizedevents.models import NonLocalizedEvent, EventLocalization, EventCandidate
from tom_surveys.models import SurveyObservationRecord
from tom_treasuremap.reporting import report_to_treasure_map
from .models import Candidate, SurveyFieldCredibleRegion
from .tables import TargetTable
from .filters import CandidateFilter, CSSFieldCredibleRegionFilter, NonLocalizedEventFilter
from .forms import TargetReportForm, TargetClassifyForm
from .forms import NonLocalizedEventFormHelper, CandidateFormHelper
from .forms import TNS_FILTER_CHOICES, TNS_INSTRUMENT_CHOICES, TNS_CLASSIFICATION_CHOICES
from .forms import TNS_GROUP_CHOICES, TNS_DATA_SOURCE_GROUP_CHOICES
from .forms import TNS_REPORTER_GROUPS, build_reporter

from .hooks import vet_or_post_error, update_or_create_target_extra, target_run_mpc
from .templatetags.skymap_extras import get_preferred_localization
from .templatetags.target_extras import split_name

import json
import requests
import time
from io import StringIO

import paramiko
import os
import re

TNS = settings.DATA_SERVICES['TNS']  # includes the API credentials
TNS_URL = TNS['base_url'].rstrip('/')
TNS_MARKER = 'tns_marker' + json.dumps({'tns_id': TNS['bot_id'], 'type': 'bot', 'name': TNS['bot_name']})
TNS_FILTER_IDS = {name: fid for fid, name in TNS_FILTER_CHOICES}
TNS_INSTRUMENT_IDS = {name.upper(): iid for iid, name in TNS_INSTRUMENT_CHOICES}
TNS_INSTRUMENT_IDS.update({name.split(' - ')[0].upper(): iid for iid, name in TNS_INSTRUMENT_CHOICES[2:]})
TNS_INSTRUMENT_IDS.update({name.split(' - ')[1].upper(): iid for iid, name in TNS_INSTRUMENT_CHOICES[2:]})
TNS_CLASSIFICATION_IDS = {name: cid for cid, name in TNS_CLASSIFICATION_CHOICES}
TNS_GROUP_IDS = {name: gid for gid, name in TNS_GROUP_CHOICES}
TNS_DATA_SOURCE_GROUP_IDS = {name: gid for gid, name in TNS_DATA_SOURCE_GROUP_CHOICES}

TNS_INSTRUMENT_IDS['ZTF'] = 196
TNS_GROUP_IDS['FTN'] = 38
TNS_GROUP_IDS['FTS'] = 38
TNS_GROUP_IDS['MMT'] = 52
TNS_GROUP_IDS['mmt'] = 52
TNS_GROUP_IDS['Bok'] = 52
TNS_GROUP_IDS['SOAR'] = 177
TNS_GROUP_IDS['DECam'] = 178
TNS_DATA_SOURCE_GROUP_IDS['DECam'] = 178

logger = logging.getLogger(__name__)

def guess_tns_filter_id(reduceddatum):
    """
    Stop-gap solution for translating TOM filter names to TNS filter names. TODO: improve this
    """
    filter_name = reduceddatum.bandpass
    if filter_name in TNS_FILTER_IDS:
        return TNS_FILTER_IDS[filter_name]

    source = re.sub(r' \(.*\)', '', re.sub('[-_ ].*', '', reduceddatum.telescope or reduceddatum.source_name))
    if filter_name == 'o':
        full_filter_name = 'orange'
    elif filter_name == 'c':
        full_filter_name = 'cyan'
    elif filter_name == 'w' and source == 'ATLAS':
        full_filter_name = 'wide'
    else:
        full_filter_name = filter_name
    specific_filter_name = f'{full_filter_name}-{source}'
    if specific_filter_name in TNS_FILTER_IDS:
        return TNS_FILTER_IDS[specific_filter_name]

    if filter_name in ['U', 'B', 'V']:
        generic_filter_name = filter_name + '-Johnson'
    elif filter_name in ['R', 'I']:
        generic_filter_name = filter_name + '-Cousins'
    elif filter_name in ['J', 'H', 'K']:
        generic_filter_name = filter_name + '-Bessell'
    elif filter_name in ['u', 'g', 'r', 'i', 'z']:
        generic_filter_name = filter_name + '-Sloan'
    elif filter_name in ['y', 'w']:
        generic_filter_name = filter_name + '-PS1'
    else:
        generic_filter_name = filter_name
    if generic_filter_name in TNS_FILTER_IDS:
        return TNS_FILTER_IDS[generic_filter_name]

    return 0  # Other


class CandidateListView(FilterView):
    """
    View for listing candidates in the TOM.
    """
    template_name = 'tom_targets/candidate_list.html'
    paginate_by = 100
    strict = False
    model = Candidate
    filterset_class = CandidateFilter
    formhelper_class = CandidateFormHelper

    def get_filterset(self, filterset_class):
        kwargs = self.get_filterset_kwargs(filterset_class)
        filterset = filterset_class(**kwargs)
        filterset.form.helper = self.formhelper_class()
        return filterset

    def get_queryset(self):
        """
        Gets the set of ``Candidate`` objects associated with ``Target`` objects that the user has permission to view.

        :returns: Set of ``Candidate`` objects
        :rtype: QuerySet
        """
        return super().get_queryset().filter(
            target__in=targets_for_user(self.request.user, Target.objects.all(), 'view_target')
        ).annotate(detections=Count('target__candidate'))


def upload_files_to_tns(files, sandbox=False):
    """
    Upload files to the Transient Name Server according to this manual:
    https://sandbox.wis-tns.org/sites/default/files/api/TNS_bulk_reports_manual.pdf
    """
    json_data = {'api_key': TNS['api_key']}
    tns_url = TNS_URL.replace('www.', 'sandbox.') if sandbox else TNS_URL
    response = requests.post(tns_url + '/api/set/file-upload', headers={'User-Agent': TNS_MARKER}, data=json_data, files=files)
    response.raise_for_status()
    new_filenames = response.json()['data']
    logger.info(f"Uploaded {', '.join(new_filenames)} to the TNS")
    return new_filenames


def send_tns_report(data, sandbox=False):
    """
    Send a JSON bulk report to the Transient Name Server according to this manual:
    https://sandbox.wis-tns.org/sites/default/files/api/TNS_bulk_reports_manual.pdf
    """
    json_data = {'api_key': TNS['api_key'], 'data': data}
    tns_url = TNS_URL.replace('www.', 'sandbox.') if sandbox else TNS_URL
    response = requests.post(tns_url + '/api/set/bulk-report', headers={'User-Agent': TNS_MARKER}, data=json_data)
    response.raise_for_status()
    report_id = response.json()['data']['report_id']
    logger.info(f'Sent TNS report ID {report_id:d}')
    return report_id


def get_tns_report_reply(report_id, request, sandbox=False):
    """
    Get feedback from the Transient Name Server in response to a bulk report according to this manual:
    https://sandbox.wis-tns.org/sites/default/files/api/TNS_bulk_reports_manual.pdf

    Posts an informational message in a banner on the page using ``request``
    """
    json_data = {'api_key': TNS['api_key'], 'report_id': report_id}
    tns_url = TNS_URL.replace('www.', 'sandbox.') if sandbox else TNS_URL
    for _ in range(6):
        time.sleep(5)
        response = requests.post(tns_url + '/api/get/bulk-report-reply', headers={'User-Agent': TNS_MARKER}, data=json_data)
        if response.status_code <= 400:  # 400 is not a technical failure, so we want feedback
            break
    else:
        response.raise_for_status()
    feedback_section = response.json()['data']['feedback']
    feedbacks = []
    if 'at_report' in feedback_section:
        feedbacks += feedback_section['at_report']
    if 'classification_report' in feedback_section:
        feedbacks += feedback_section['classification_report'][0]['classification_messages']
    for feedback in feedbacks:
        if '100' in feedback:  # transient object was inserted
            iau_name = 'AT' + feedback['100']['objname']
            log_message = f'New transient {iau_name} was created'
            logger.info(log_message)
            messages.success(request, log_message)
            break
        elif '101' in feedback:  # transient object exists
            iau_name = feedback['101']['prefix'] + feedback['101']['objname']
            log_message = f'Existing transient {iau_name} was reported'
            logger.info(log_message)
            messages.info(request, log_message)
            break
        elif '121' in feedback:  # object name prefix has changed
            iau_name = feedback['121']['new_object_name']
            log_message = f'Transient name changed to {iau_name}'
            logger.info(log_message)
            messages.success(request, log_message)
            break
        elif '103' in feedback:  # submitted (no name change)
            iau_name = None
            break
        elif feedback.get('ra', {}).get('value', {}).get('5'):  # duplicate report
            log_message = feedback['ra']['value']['5'].get('message')
            logger.error(log_message)
            messages.error(request, log_message)
            break
    else:  # this should never happen
        iau_name = None
        log_message = 'Unknown problem getting response from TNS (this should never happen)'
        logger.error(log_message)
        messages.error(request, log_message)
    return iau_name


class TargetReportView(PermissionListMixin, TemplateResponseMixin, FormMixin, ProcessFormView):
    """
    View that handles reporting a target to the TNS.
    """
    form_class = TargetReportForm
    template_name = 'tom_targets/targetreport_form.html'

    #def get_context_data(self, **kwargs):
     #   context = super().get_context_data(**kwargs)
      #  context['target'] = Target.objects.get(pk=self.kwargs['pk'])
       # return context
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['target'] = Target.objects.get(pk=self.kwargs['pk'])
        # data for the JS that refills the Reporter field when the reporting group changes
        context['reporter_groups'] = TNS_REPORTER_GROUPS
        context['user_full_name'] = self.request.user.get_full_name()
        return context

    def get_initial(self):
        target = Target.objects.get(pk=self.kwargs['pk'])
        initial = {
            'ra': target.ra,
            'dec': target.dec,
            #'reporter': f'{self.request.user.get_full_name()}',
            'reporter': build_reporter(self.request.user.get_full_name()),
        }
        alias = target.aliases.first()
        if alias:
            initial['internal_name'] = alias.name
        first_det = target.photometryreduceddatum_set.filter(brightness__isnull=False).order_by('timestamp').first()
        if first_det:
            initial['observation_date'] = first_det.timestamp.isoformat(sep=' ', timespec='milliseconds')[:-6]
            initial['flux'] = first_det.brightness
            initial['flux_error'] = first_det.brightness_error
            initial['limiting_flux'] = first_det.limit
            initial['filter'] = guess_tns_filter_id(first_det)
            initial['instrument'] = TNS_INSTRUMENT_IDS.get(first_det.telescope or first_det.source_name)
            initial['data_source_group'] = TNS_DATA_SOURCE_GROUP_IDS.get(first_det.telescope or first_det.source_name)

            last_nondet = target.photometryreduceddatum_set.filter(
                brightness__isnull=True, timestamp__lt=first_det.timestamp).order_by('timestamp').last()
            if last_nondet:
                initial['nondetection_date'] = last_nondet.timestamp.isoformat(sep=' ', timespec='milliseconds')[:-6]
                initial['nondetection_limit'] = last_nondet.limit
                initial['nondetection_filter'] = guess_tns_filter_id(last_nondet)
                initial['nondetection_instrument'] = TNS_INSTRUMENT_IDS.get(last_nondet.telescope or last_nondet.source_name)
            else:
                initial['archive'] = 0
        # pre-fill Host name + Host redshift from the galaxy the user picked on the Host Galaxies tab
        preferred = target.targetextra_set.filter(key='Preferred Host Galaxy').first()
        if preferred is not None:
            galaxy = json.loads(preferred.value)
            if galaxy.get('ID'):
                initial['host_name'] = galaxy['ID']
            z = galaxy.get('z')
            if isinstance(z, (int, float)) and 0. < z < 20.:  # skip the -999 "no redshift" values
                initial['host_redshift'] = z
        return initial

    def form_valid(self, form):
        if ((form.cleaned_data['nondetection_date'] and form.cleaned_data['nondetection_limit']
             and form.cleaned_data['nondetection_filter'] and form.cleaned_data['nondetection_instrument']
             and form.cleaned_data['nondetection_units'])
            or (form.cleaned_data['archive'] and form.cleaned_data['archival_remarks'])):
            send_to_sandbox = form.cleaned_data['send_to_sandbox']
            report_id = send_tns_report(form.generate_tns_report(), sandbox=send_to_sandbox)
            iau_name = get_tns_report_reply(report_id, self.request, sandbox=send_to_sandbox)

            # update the target name
            if iau_name is not None and not send_to_sandbox:
                target = Target.objects.get(pk=self.kwargs['pk'])
                target.name = iau_name
                target.save()
            return redirect(self.get_success_url())
        else:
            messages.error(self.request, 'Either nondetection (date, instrument, limit, units, filter) or archival info is required.')
            return self.render_to_response(self.get_context_data(form=form))

    def get_success_url(self):
        return reverse_lazy('targets:detail', kwargs=self.kwargs)



class SelectHostGalaxyView(LoginRequiredMixin, RedirectView):
    """
    Records which host galaxy the user picked on the Host Galaxies tab.
    Stores it as a 'Preferred Host Galaxy' TargetExtra so the report form can use it later.
    """
    def get(self, request, *args, **kwargs):
        target = Target.objects.get(pk=kwargs['pk'])
        index = kwargs['index']

        te = target.targetextra_set.filter(key='Host Galaxies').first()
        galaxies = json.loads(te.value) if te is not None else None

        if not galaxies or index < 0 or index >= len(galaxies):
            messages.error(request, 'Could not find the selected host galaxy.')
        else:
            galaxy = galaxies[index]
            update_or_create_target_extra(target, 'Preferred Host Galaxy', json.dumps(galaxy))
            messages.success(request, f"Selected {galaxy.get('ID')} as the preferred host galaxy.")

        referer = request.META.get('HTTP_REFERER')
        if referer:
            return HttpResponseRedirect(referer)
        return HttpResponseRedirect(reverse_lazy('targets:detail', kwargs={'pk': kwargs['pk']}) + '?tab=host-galaxy')


class ClearHostGalaxyView(LoginRequiredMixin, RedirectView):
    """Removes the user's preferred host galaxy so the report form host fields stay blank."""
    def get(self, request, *args, **kwargs):
        target = Target.objects.get(pk=kwargs['pk'])
        target.targetextra_set.filter(key='Preferred Host Galaxy').delete()
        messages.success(request, 'Cleared the preferred host galaxy.')
        referer = request.META.get('HTTP_REFERER')
        if referer:
            return HttpResponseRedirect(referer)
        return HttpResponseRedirect(reverse_lazy('targets:detail', kwargs={'pk': kwargs['pk']}) + '?tab=host-galaxy')

class TargetClassifyView(PermissionListMixin, TemplateResponseMixin, FormMixin, ProcessFormView):
    """
    View that handles classifying a target on the TNS.
    """
    form_class = TargetClassifyForm
    template_name = 'tom_targets/targetclassify_form.html'

    #def get_context_data(self, **kwargs):
     #   context = super().get_context_data(**kwargs)
      #  context['target'] = Target.objects.get(pk=self.kwargs['pk'])
       # return context
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['target'] = Target.objects.get(pk=self.kwargs['pk'])
        # data for the JS that refills the Reporter field when the reporting group changes
        context['reporter_groups'] = TNS_REPORTER_GROUPS
        context['user_full_name'] = self.request.user.get_full_name()
        return context

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['target'] = Target.objects.get(pk=self.kwargs['pk'])
        return kwargs

    def get_initial(self):
        target = Target.objects.get(pk=self.kwargs['pk'])
        initial = {
            'name': split_name(target.name)['basename'],
        # 'classifier': f'{self.request.user.get_full_name()}',
          'classifier': build_reporter(self.request.user.get_full_name()),
        }
        classifications = target.targetextra_set.filter(key='Classification')
        if classifications.exists():
            classification = classifications.first().value
            if classification in TNS_CLASSIFICATION_IDS:
                initial['classification'] = (TNS_CLASSIFICATION_IDS[classification], classification)
        redshift = target.targetextra_set.filter(key='Redshift')
        if redshift.exists():
            initial['redshift'] = redshift.first().value
        if target.spectroscopyreduceddatum_set.exists():
            spectrum = target.spectroscopyreduceddatum_set.latest()
            initial['observation_date'] = spectrum.timestamp.isoformat(sep=' ', timespec='milliseconds')[:-6]
            initial['spectrum'] = spectrum.pk
            initial['group'] = TNS_GROUP_IDS.get(spectrum.source_name)
            initial['instrument'] = TNS_INSTRUMENT_IDS.get(spectrum.telescope or spectrum.source_name)
        return initial

    def form_valid(self, form):
        if form.cleaned_data['ascii_file'] or form.cleaned_data['spectrum']:
            send_to_sandbox = form.cleaned_data['send_to_sandbox']
            new_filenames = upload_files_to_tns(form.files_to_upload(), sandbox=send_to_sandbox)
            report_id = send_tns_report(form.generate_tns_report(new_filenames), sandbox=send_to_sandbox)
            iau_name = get_tns_report_reply(report_id, self.request, sandbox=send_to_sandbox)

            # update the target name
            if iau_name is not None and not send_to_sandbox:
                target = Target.objects.get(pk=self.kwargs['pk'])
                target.name = iau_name
                target.save()

                classification = dict(TNS_CLASSIFICATION_CHOICES)[int(form.cleaned_data['classification'])]
                update_or_create_target_extra(target, 'Classification', classification)
                messages.success(self.request, f"Classification set to {classification}")
                if form.cleaned_data['redshift']:
                    update_or_create_target_extra(target, 'Redshift', form.cleaned_data['redshift'])
                    messages.success(self.request, f"Redshift set to {form.cleaned_data['redshift']}")

            return redirect(self.get_success_url())
        else:
            messages.error(self.request, 'Either ASCII file or spectrum is required.')
            return self.render_to_response(self.get_context_data(form=form))

    def get_success_url(self):
        return reverse_lazy('targets:detail', kwargs=self.kwargs)


class ObservationCreateView(OldObservationCreateView):
    """
    Modify the built-in ObservationCreateView to populate any "magnitude" field with the latest observed magnitude
    """
    template_name = 'tom_observations/observation_form.html'

    def get_initial(self):
        initial = super().get_initial()
        target = self.get_target()
        if target.photometryreduceddatum_set.exists():
            latest_photometry = target.photometryreduceddatum_set.latest()
            initial['magnitude'] = latest_photometry.brightness or latest_photometry.limit
        return initial


class TargetGroupingAddRemoveView(LoginRequiredMixin, View):
    """
    Adds a single target to, or removes it from, a target group, then returns to the target's Manage Groups tab.
    Permission checks and success/error messages are handled by the tom_targets.groups helpers.
    """
    def post(self, request, *args, **kwargs):
        grouping = TargetList.objects.filter(pk=request.POST.get('grouping') or None).first()
        if grouping is None:
            messages.error(request, 'Please select a target group.')
        elif 'add' in request.POST:
            add_selected_to_grouping([kwargs['pk']], grouping, request)
        elif 'remove' in request.POST:
            remove_selected_from_grouping([kwargs['pk']], grouping, request)
        return redirect(reverse('targets:detail', kwargs={'pk': kwargs['pk']}) + '?tab=manage-groups')


# name prefixes users may leave off when typing a target name into the add-to-group form
OPTIONAL_NAME_PREFIXES = ['', 'AT', 'SN', 'TDE']


class TargetGroupAddByNameView(LoginRequiredMixin, View):
    """
    Adds a target, looked up by exact name (optionally missing an AT/SN/TDE prefix), to a target group, then returns
    to that group's target list.
    Permission checks and success/error messages are handled by the tom_targets.groups helper.
    """
    def post(self, request, *args, **kwargs):
        grouping = TargetList.objects.filter(pk=kwargs['pk']).first()
        if grouping is None:
            messages.error(request, 'Target group not found.')
            return redirect(reverse('targets:list'))
        name = request.POST.get('name', '').strip()
        names = [prefix + name for prefix in OPTIONAL_NAME_PREFIXES]
        targets = targets_for_user(request.user, Target.objects.filter(name__in=names), 'view_target') if name else []
        if len(targets) == 1:
            add_selected_to_grouping([targets[0].pk], grouping, request)
        elif not targets:
            messages.error(request, f"No target found named '{name}'.")
        else:
            messages.error(request, f"Multiple targets match '{name}'. Please add it from the target's page.")
        return redirect(grouping.get_absolute_url())


class TargetGroupNameSuggestView(LoginRequiredMixin, View):
    """
    Returns dropdown items for the add-by-name form's autocomplete: viewable targets whose name starts with the typed
    text (optionally missing an AT/SN/TDE prefix), excluding targets already in the group and unconfirmed candidates (names starting
    with J). Matching is a case-sensitive prefix so it can use the name index; the target table is far too large
    for icontains, which forces a full table scan.
    """
    def get(self, request, *args, **kwargs):
        name = request.GET.get('name', '').strip()
        if len(name) < 2:
            return HttpResponse('')
        targets = targets_for_user(request.user, Target.objects.all(), 'view_target') \
            .filter(reduce(or_, [Q(name__startswith=prefix + name) for prefix in OPTIONAL_NAME_PREFIXES])) \
            .exclude(name__startswith='J').exclude(targetlist__pk=kwargs['pk']) \
            .values_list('name', flat=True).order_by('name')[:20]
        return HttpResponse(format_html_join(
            '', '<button type="button" class="list-group-item list-group-item-action" data-name="{}">{}</button>',
            ((n, n) for n in targets)))


GROUP_ACCESS_PERMS = {
    'none': [],
    'view': ['tom_targets.view_targetlist'],
    'edit': ['tom_targets.view_targetlist', 'tom_targets.change_targetlist'],
}


class TargetGroupPermissionsView(LoginRequiredMixin, View):
    """
    Lets anyone who can modify a target group (its creator, or a superuser) choose which user groups can view it,
    or view and add/remove targets from it.
    """
    def get_grouping(self, request, pk):
        grouping = get_object_or_404(TargetList, pk=pk)
        if not request.user.has_perm('tom_targets.change_targetlist', grouping):
            raise PermissionDenied
        return grouping

    def get(self, request, *args, **kwargs):
        grouping = self.get_grouping(request, kwargs['pk'])
        current = get_groups_with_perms(grouping, attach_perms=True)
        rows = []
        for group in Group.objects.order_by('name'):
            perms = current.get(group, [])
            access = 'edit' if 'change_targetlist' in perms else 'view' if 'view_targetlist' in perms else 'none'
            rows.append((group, access))
        return render(request, 'custom_code/group_permissions.html', {'grouping': grouping, 'rows': rows})

    def post(self, request, *args, **kwargs):
        grouping = self.get_grouping(request, kwargs['pk'])
        for group in Group.objects.all():
            access = request.POST.get(f'group-{group.id}', 'none')
            wanted = GROUP_ACCESS_PERMS.get(access, [])
            for perm in GROUP_ACCESS_PERMS['edit']:
                if perm in wanted:
                    assign_perm(perm, group, grouping)
                else:
                    remove_perm(perm, group, grouping)
        messages.success(request, f'Updated group access for {grouping.name}.')
        return redirect(reverse('custom_code:group-permissions', kwargs={'pk': grouping.pk}))


class TargetVettingView(LoginRequiredMixin, RedirectView):
    """
    View that runs or reruns the kilonova candidate vetting code and stores the results
    """
    def get(self, request, *args, **kwargs):
        """
        Method that handles the GET requests for this view. Calls the kilonova vetting code.
        """
        target = Target.objects.get(pk=kwargs['pk'])
        run_mpc = 'run_mpc' in request.GET
        run_atlas = 'run_atlas' in request.GET
        banners, errors = vet_or_post_error(target, created=True, run_mpc=run_mpc, run_atlas=run_atlas)
        for banner in banners:
            messages.success(request, banner)
        for error in errors:
            messages.error(request, error)
            
        return HttpResponseRedirect(self.get_redirect_url())

    def get_redirect_url(self):
        """
        Returns redirect URL as specified in the HTTP_REFERER field of the request.

        :returns: referer
        :rtype: str
        """
        referer = self.request.META.get('HTTP_REFERER', '/')
        return referer

class TargetMPCView(LoginRequiredMixin, RedirectView):
    """
    View that runs or reruns the kilonova candidate vetting code and stores the results
    """
    def get(self, request, *args, **kwargs):
        """
        Method that handles the GET requests for this view. Calls the kilonova vetting code.
        """
        # get all detections of the target in question
        phot = PhotometryReducedDatum.objects.filter(target_id=kwargs["pk"], brightness__isnull=False)
        if phot.exists():
            messages.info(request, "Running minor planet checker. Refresh after ~1 minute to see matches.")
            target_run_mpc.enqueue(phot.latest().id)  # check the latest detection
        else:
            messages.error(request, "Must have at least one photometric detection to run minor planet checker.")

        return HttpResponseRedirect(self.get_redirect_url())

    def get_redirect_url(self):
        """
        Returns redirect URL as specified in the HTTP_REFERER field of the request.

        :returns: referer
        :rtype: str
        """
        referer = self.request.META.get('HTTP_REFERER', '/')
        return referer


class TargetSendToSNExView(LoginRequiredMixin, View):
    """
    View that sends the basic target information from Saguaro to SNEx.
    Requires a SNEx API token to be set from a production account.
    """
    def post(self, request, *args, **kwargs):
        """
        Method that handles the POST requests for this view.
        """
        target = get_object_or_404(targets_for_user(request.user, Target.objects.all(), 'view_target'), pk=kwargs['pk'])
        try:
            response = requests.post(
                f'{settings.SNEX_URL}/api/targets/',
                headers={'Authorization': f'Token {settings.SNEX_API_TOKEN}'},
                json={
                    'name': target.name,
                    'type': target.type,
                    'ra': target.ra,
                    'dec': target.dec,
                    'aliases': [{'name': alias.name} for alias in target.aliases.all()],
                },
                timeout=30,
            )
            response.raise_for_status()
        except requests.HTTPError:
            logger.error(f'SNEx rejected {target.name}: {response.status_code} {response.text}')
            json_response = response.headers.get('Content-Type') == 'application/json'
            error = response.json().get('detail', response.reason) if json_response else response.reason
            messages.error(request, f'SNEx did not accept {target.name} ({response.status_code}): {error}')
        except requests.RequestException as e:
            logger.error(f'Could not reach SNEx for {target.name}: {e}')
            messages.error(request, 'Could not reach SNEx.')
        else:
            snex_target_url = f"{settings.SNEX_URL}/targets/{response.json()['id']}/"
            return HttpResponse(headers={'HX-Trigger': json.dumps({'snex-target-ready': {'url': snex_target_url}})})
        return render(request, 'tom_common/partials/messages.html')


class TargetNameSearchView(OldTargetNameSearchView):
    """
    View for searching by target name. If the search returns one result, the view redirects to the corresponding
    TargetDetailView. Otherwise, the view redirects to the TargetListView.
    """

    def get(self, request, *args, **kwargs):
        self.kwargs['name'] = request.GET.get('name').strip()
        return super().get(request, *args, **kwargs)


def _count_for_target(model):
    """Per-target row count of ``model`` as a correlated subquery, for use in annotate()."""
    return Coalesce(Subquery(
        model.objects.filter(target=OuterRef('pk'))
        .order_by().values('target').annotate(c=Count('pk')).values('c')
    ), 0)


class TargetListView(OldTargetListView):
    """
    View for listing targets in the TOM. Only shows targets that the user is authorized to view. Requires authorization.

    Same as the built-in TargetListView but does not display unconfirmed candidates (names starting with "J"),
    and adds distance, photometry/spectra count, and latest detection columns.
    """
    table_class = TargetTable

    def get_queryset(self):
        latest_det = PhotometryReducedDatum.objects.filter(
            target=OuterRef('pk'), brightness__isnull=False).order_by('-timestamp')
        return super().get_queryset().exclude(name__startswith='J').annotate(
            n_photometry=_count_for_target(PhotometryReducedDatum),
            n_spectra=_count_for_target(SpectroscopyReducedDatum),
            latest_det_mag=Subquery(latest_det.values('brightness')[:1]),
            latest_det_time=Subquery(latest_det.values('timestamp')[:1]),
        )

    def get_context_data(self, *args, **kwargs):
        context = super().get_context_data(*args, **kwargs)
        # when viewing a single group the user can modify, show a form to add targets to it by name
        group_id = self.request.GET.get('targetlist__name', '')
        group = TargetList.objects.filter(pk=group_id).first() if group_id.isdigit() else None
        if group is not None and self.request.user.has_perm('tom_targets.change_targetlist', group):
            context['current_group'] = group
        return context


class CSSFieldListView(FilterView):
    """
    View for listing candidates in the TOM.
    """
    template_name = 'tom_nonlocalizedevents/cssfield_list.html'
    paginate_by = 100
    strict = False
    model = SurveyFieldCredibleRegion
    filterset_class = CSSFieldCredibleRegionFilter

    def get_eventlocalization(self):
        if 'localization_id' in self.kwargs:
            return EventLocalization.objects.get(id=self.kwargs['localization_id'])
        elif 'event_id' in self.kwargs:
            nle = NonLocalizedEvent.objects.get(event_id=self.kwargs['event_id'])
            return get_preferred_localization(nle)

    def get_nonlocalizedevent(self):
        if 'localization_id' in self.kwargs:
            localization = EventLocalization.objects.get(id=self.kwargs['localization_id'])
            return localization.nonlocalizedevent
        elif 'event_id' in self.kwargs:
            return NonLocalizedEvent.objects.get(event_id=self.kwargs['event_id'])

    def get_queryset(self):
        queryset = super().get_queryset()
        localization = self.get_eventlocalization()
        if localization is None:
            return queryset.none()
        else:
            return queryset.filter(localization=localization)

    def get_context_data(self, *, object_list=None, **kwargs):
        context = super().get_context_data(object_list=object_list, **kwargs)
        context['nonlocalizedevent'] = self.get_nonlocalizedevent()
        context['eventlocalization'] = self.get_eventlocalization()
        return context


def generate_prog_file(css_credible_regions):
    return ','.join([cr.survey_field.name for cr in css_credible_regions]) + '\n'


def submit_to_css(css_credible_regions, event_id, request=None):
    filenames = []
    try:
        with paramiko.SSHClient() as ssh:
            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            ssh.connect(settings.CSS_HOSTNAME, username=settings.CSS_USERNAME,
                        disabled_algorithms={'pubkeys': ['rsa-sha2-256', 'rsa-sha2-512']})
            # See https://www.paramiko.org/changelog.html#2.9.0 for why disabled_algorithms is required
            sftp = ssh.open_sftp()
            for i, group in enumerate(css_credible_regions):
                filename = f'Saguaro_{event_id}_{i + 1:d}.prog'
                filenames.append(filename)
                with sftp.open(os.path.join(settings.CSS_DIRNAME, filename), 'w') as f:
                    f.write(generate_prog_file(group))
                banner = f'Submitted {filename} to CSS'
                logger.info(banner)
                if request is not None:
                    messages.success(request, banner)
    except Exception as e:
        logger.error(str(e))
        if request is not None:
            messages.error(request, str(e))
    return filenames


def create_observation_records(credible_regions, observation_id, user, facility, parameters=None):
    records = []
    for group, oid in zip(credible_regions, observation_id):
        for cr in group:
            record = SurveyObservationRecord.objects.create(
                survey_field=cr.survey_field,
                user=user,
                facility=facility,
                parameters=parameters or {},
                observation_id=oid,
                status='PENDING',
                scheduled_start=cr.scheduled_start,
            )
            cr.observation_record = record
            cr.save()
            records.append(record)
    return records


class CSSFieldExportView(CSSFieldListView):
    """
    View that handles the export of CSS Fields to .prog file(s).
    """
    def post(self, request, *args, **kwargs):
        css_credible_regions = self.get_selected_fields(request)
        text = ''.join([generate_prog_file(group) for group in css_credible_regions])
        file_buffer = StringIO(text)
        file_buffer.seek(0)  # goto the beginning of the buffer
        response = StreamingHttpResponse(file_buffer, content_type="text/ascii")
        nle = self.get_nonlocalizedevent()
        filename = f"Saguaro_{nle.event_id}.prog"
        response['Content-Disposition'] = 'attachment; filename="{}"'.format(filename)
        return response

    def get_selected_fields(self, request):
        target_ids = None if request.POST.get('isSelectAll') == 'True' else request.POST.getlist('selected-target')
        localization = self.get_eventlocalization()
        credible_regions = localization.surveyfieldcredibleregions.filter(group__isnull=False)
        if target_ids is not None:
            credible_regions = credible_regions.filter(id__in=target_ids)
        group_numbers = list(credible_regions.order_by('group').values_list('group', flat=True).distinct())
        # evaluate this as a list now to maintain the order
        groups = [list(credible_regions.filter(group=g).order_by('rank_in_group')) for g in group_numbers]
        return groups


class CSSFieldSubmitView(LoginRequiredMixin, RedirectView, CSSFieldExportView):
    """
    View that handles the submission of CSS Fields to CSS and reporting to the GW Treasure Map.
    """
    def post(self, request, *args, **kwargs):
        """
        Method that handles the POST requests for this view.
        """
        css_credible_regions = self.get_selected_fields(request)
        nle = self.get_nonlocalizedevent()
        filenames = submit_to_css(css_credible_regions, nle.event_id, request=request)
        params = {'pos_angle': 0., 'depth': 20.5, 'depth_unit': 'ab_mag', 'band': 'open'}
        records = create_observation_records(css_credible_regions, filenames, request.user, 'CSS', params)
        response = report_to_treasure_map(records, nle)
        for message in response['SUCCESSES']:
            messages.success(request, message)
        for message in response['WARNINGS']:
            messages.warning(request, message)
        for message in response['ERRORS']:
            messages.error(request, message)
        return HttpResponseRedirect(self.get_redirect_url())

    def get_redirect_url(self):
        """
        Returns redirect URL as specified in the HTTP_REFERER field of the request.

        :returns: referer
        :rtype: str
        """
        referer = self.request.META.get('HTTP_REFERER', '/')
        return referer


class NonLocalizedEventListView(FilterView):
    """
    Unadorned Django ListView subclass for NonLocalizedEvent model.
    """
    model = NonLocalizedEvent
    filterset_class = NonLocalizedEventFilter
    paginate_by = 100
    formhelper_class = NonLocalizedEventFormHelper

    def get_filterset(self, filterset_class):
        kwargs = self.get_filterset_kwargs(filterset_class)
        filterset = filterset_class(**kwargs)
        filterset.form.helper = self.formhelper_class()
        return filterset

    def get_queryset(self):
        # '-created' is most recent first
        qs = NonLocalizedEvent.objects.order_by('-created')
        return qs


class GWListView(NonLocalizedEventListView):
    """
    Unadorned Django ListView subclass for NonLocalizedEvent model.
    """
    template_name = 'tom_nonlocalizedevents/gw_list.html'

    def get_queryset(self):
        qs = NonLocalizedEvent.objects.filter(event_type='GW').order_by('-created')
        return qs


class GRBListView(NonLocalizedEventListView):
    """
    Unadorned Django ListView subclass for NonLocalizedEvent model.
    """
    template_name = 'tom_nonlocalizedevents/grb_list.html'

    def get_queryset(self):
        qs = NonLocalizedEvent.objects.filter(event_type='GRB').order_by('-created')
        return qs


class NeutrinoListView(NonLocalizedEventListView):
    """
    Unadorned Django ListView subclass for NonLocalizedEvent model.
    """
    template_name = 'tom_nonlocalizedevents/neutrino_list.html'

    def get_queryset(self):
        qs = NonLocalizedEvent.objects.filter(event_type='NU').order_by('-created')
        return qs


class UnknownListView(NonLocalizedEventListView):
    """
    Unadorned Django ListView subclass for NonLocalizedEvent model.
    """
    template_name = 'tom_nonlocalizedevents/unknown_list.html'

    def get_queryset(self):
        qs = NonLocalizedEvent.objects.filter(event_type='UNK').order_by('-created')
        return qs


class EventCandidateCreateView(LoginRequiredMixin, RedirectView):
    """
    View that handles the association of a target with a NonLocalizedEvent on a button press
    """
    def get(self, request, *args, **kwargs):
        """
        Method that handles the GET requests for this view.
        """
        nonlocalizedevent = NonLocalizedEvent.objects.get(event_id=self.kwargs['event_id'])
        target = Target.objects.get(id=self.kwargs['target_id'])
        viability_reason = f'added from candidates list by {self.request.user.first_name}'
        EventCandidate.objects.create(nonlocalizedevent=nonlocalizedevent, target=target,
                                      viability_reason=viability_reason)
        return HttpResponseRedirect(self.get_redirect_url())

    def get_redirect_url(self):
        """
        Returns redirect URL as specified in the HTTP_REFERER field of the request.

        :returns: referer
        :rtype: str
        """
        referer = self.request.META.get('HTTP_REFERER', '/')
        return referer
