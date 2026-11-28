# optermx: services/app_info.py

"""
Usage:  from services.app_info import AppInfo
then:   version = AppInfo.APP_VERSION
"""
class AppInfo:
    ORG_NAME = "Outpostpmx"       # impacts the data directory root

    APP_NAME = "Optermx"
    TITLE = "Optermx"

    APP_VERSION = "26.11.1"         # CalVer + release-in-month
    APP_MARKER = "261127.2202"      # optional: can be injected during packaging

    APP_WEBSITE = "https://outpostpm.org"

    
