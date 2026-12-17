from django.urls import path

from .views import CandidateListView, TargetReportView, TargetClassifyView, TargetVettingView, TargetMPCView
from .views import ObservationCreateView, TargetNameSearchView, TargetListView
from .views import CSSFieldListView, GWListView, GRBListView, NeutrinoListView, UnknownListView
from .views import CSSFieldExportView, CSSFieldSubmitView, EventCandidateCreateView
from tom_nonlocalizedevents.views import SupereventIdView
from .views import SelectHostGalaxyView, ClearHostGalaxyView, TargetGroupingAddRemoveView, TargetGroupAddByNameView
from .views import TargetGroupNameSuggestView, TargetGroupPermissionsView, TargetSendToSNExView



# NEW: Import DECam thumbnail view
from .decam_views import DecamCandidateView, DecamCandidateListView
from tom_common.api_router import SharedAPIRootRouter

router = SharedAPIRootRouter()

app_name = 'custom_code'

urlpatterns = [
    path('candidates/', CandidateListView.as_view(), name='candidates'),
    path('targets/<int:pk>/report/', TargetReportView.as_view(), name='report'),
    path('targets/<int:pk>/classify/', TargetClassifyView.as_view(), name='classify'),
    path('targets/<int:pk>/select-host/<int:index>/', SelectHostGalaxyView.as_view(), name='select-host'),
    path('targets/<int:pk>/clear-host/', ClearHostGalaxyView.as_view(), name='clear-host'),
    path('targets/<int:pk>/groups/', TargetGroupingAddRemoveView.as_view(), name='target-groups'),
    path('targets/groups/<int:pk>/add/', TargetGroupAddByNameView.as_view(), name='group-add-target'),
    path('targets/groups/<int:pk>/suggest/', TargetGroupNameSuggestView.as_view(), name='group-suggest-target'),
    path('targets/groups/<int:pk>/permissions/', TargetGroupPermissionsView.as_view(), name='group-permissions'),
    path('targets/<int:pk>/vet/', TargetVettingView.as_view(), name='vet'),
    path('targets/<int:pk>/mpc/', TargetMPCView.as_view(), name='mpc'),
    path('targets/<int:pk>/send-to-snex/', TargetSendToSNExView.as_view(), name='send-to-snex'),
    path('targets/search/', TargetNameSearchView.as_view(), name='search'),
    path('targets/', TargetListView.as_view(), name='list'),
    path('observations/<str:facility>/create/', ObservationCreateView.as_view(), name='create'),
    path('nonlocalizedevents/gw/', GWListView.as_view(), name='gw-list'),
    path('nonlocalizedevents/grb/', GRBListView.as_view(), name='grb-list'),
    path('nonlocalizedevents/neutrino/', NeutrinoListView.as_view(), name='neutrino-list'),
    path('nonlocalizedevents/unknown/', UnknownListView.as_view(), name='unknown-list'),
    path('nonlocalizedevents/<str:event_id>/', SupereventIdView.as_view(), name='event-detail'),  # prioritize event_id
    path('nonlocalizedevents/<int:localization_id>/cssfields/', CSSFieldListView.as_view(), name='css-fields'),
    path('nonlocalizedevents/<str:event_id>/cssfields/', CSSFieldListView.as_view(), name='css-fields-latest'),
    path('nonlocalizedevents/<int:localization_id>/cssfields/export/', CSSFieldExportView.as_view(), name='css-fields-export'),
    path('nonlocalizedevents/<int:localization_id>/cssfields/submit/', CSSFieldSubmitView.as_view(), name='css-fields-submit'),
    path('nonlocalizedevents/<str:event_id>/createcandidate/<int:target_id>/', EventCandidateCreateView.as_view(), name='create-candidate'),
   
    # DECam Candidates List
    path('decam/candidates/', DecamCandidateListView.as_view(), name='decam-candidates'), 
    # NEW: DECam thumbnail routes
    path('decam/thumbnail/<int:candidate_id>/<str:thumb_type>/', 
         DecamCandidateView.as_view(), name='decam_thumbnail'),
]
