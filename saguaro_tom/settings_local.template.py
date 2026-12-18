ALLOWED_HOST = ''       # hostname or IP address of the web server (leave blank for development)
ANTARES_API_KEY = ''    # username for ANTARES authentication
ANTARES_API_SECRET = '' # password for ANTARES authentication
ANTARES_GROUP_ID = ''   # make up a unique ID for your ANTARES alert consumer
ATLAS_API_KEY = ''      # API key for the ATLAS forced photometry server
CONTACT_EMAIL = ''      # contact email for MMT observation request notes
CSS_HOSTNAME = ''       # hostname to which to send CSS .prog files
CSS_USERNAME = ''       # username (on CSS_HOSTNAME) to which to send CSS .prog files
CSS_DIRNAME = ''        # directory (on CSS_HOSTNAME) in which to put CSS .prog files
DEBUG = False           # set to True to display error tracebacks in browser, leave False in production
EMAIL_HOST = ''         # SMTP server for sending emails
EMAIL_HOST_USER = ''    # email address for the account sending emails
EMAIL_HOST_PASSWORD = ''  # password for the account sending emails (app password for Gmail)
EMAIL_PORT = 587        # port for the SMTP server
FORCE_SCRIPT_NAME = ''  # the subdomain where you will host the site (leave blank for development)
GCN_CLIENT_ID = ''      # client ID for GCN Classic over Kafka
GCN_CLIENT_SECRET = ''  # secret key for GCN Classic over Kafka
GEM_N_API_KEY = ''      # API key for Gemini Observatory North
GEM_S_API_KEY = ''      # API key for Gemini Observatory South
HOPSKOTCH_GROUP_ID = '' # make up a unique ID for your Hopskotch alert consumer
LASAIR_TOKEN = ''       # API key for the Lasair broker
LCO_API_KEY = ''        # API key for Las Cumbres Observatory
MANAGERS = [            # list of managers who should receive registration emails
    ('Name', 'email'),
]
MMT_BINOSPEC_PROGRAMS = [] # list of (API key, human-readable name) for MMT+Binospec
MMT_MMIRS_PROGRAMS = [] # list of (API key, human-readable name) for MMT+MMIRS
MMT_MMTCAM_PROGRAMS = [] # list of (API key, human-readable name) for MMT+MMTCam
POSTGRES_DB = ''        # name of the Postgres database
POSTGRES_HOST = ''      # hostname or IP address of the Postgres database server
POSTGRES_PASSWORD = ''  # password for the Postgres database
POSTGRES_PORT = 5432    # port number for the Postgres database
POSTGRES_USER = ''      # username for the Postgres database
POSTGRES_DB2 = ''       # name of the Postgres database for catalogs
POSTGRES_HOST2 = ''     # hostname or IP address of the Postgres database server for catalogs
POSTGRES_PASSWORD2 = '' # password for the Postgres database for catalogs
POSTGRES_PORT2 = 5432   # port number for the Postgres database for catalogs
POSTGRES_USER2 = ''     # username for the Postgres database for catalogs
SAVE_TEST_ALERTS = False # save test gravitational-wave alerts
SCIMMA_AUTH_USERNAME = '' # username for SCIMMA authentication
SCIMMA_AUTH_PASSWORD = '' # password for SCIMMA authentication
SECRET_KEY = ''         # see https://docs.djangoproject.com/en/4.1/ref/settings/#secret-key
NLE_LINKS = [  # links to TOMs for GW event pages, {nle.event_id} is replaced by the event name (e.g., S190425z)
    ('https://tom0.edu/nonlocalizedevents/{nle.event_id}/', 'Name of TOM 0'),  # TOM corresponding to Slack workspace 0
    ('https://tom1.edu/nonlocalizedevents/{nle.event_id}/', 'Name of TOM 1'),  # TOM corresponding to Slack workspace 1
]
TARGET_LINKS = [  # links to TOMs for target pages, {target.name} is replaced by the target name (e.g., AT2017gfo)
    ('https://tom0.edu/targets/{target.id}/', 'Name of TOM 0'),  # TOM corresponding to Slack workspace 0
    ('https://tom1.edu/targets/{target.name}/', 'Name of TOM 1'),  # TOM corresponding to Slack workspace 1
]
SITE_ID = 1  # set to 1 for production site, 2 for local development
SLACK_TOKENS_GW = [  # Slack API tokens for GW alerts
    '',  # Slack workspace 0
    '',  # Slack workspace 1
]
SLACK_TOKEN_EP = ''  # Slack API token for Einstein Probe alerts
SLACK_TOKEN_TNS = ''  # Slack API token for TNS transient alerts
SLACK_TOKEN_TNS50 = ''  # Slack API token for TNS transient alerts up to 50 Mpc
TNS_API_KEY = ''        # API key for the Transient Name Server
TREASUREMAP_API_KEY = '' # API key for the Gravitational Wave Treasure Map
# the callback URL for ATLAS FP
ATLAS_CALLBACK_URL = "https://sand.as.arizona.edu/saguaro_tom/dataproducts/api/atlas_processor/"
SNEX_API_TOKEN = ''     # API token for the SAGUARO service account on SNEx
SNEX_URL = ''           # base URL of SNEx, without the trailing slash
