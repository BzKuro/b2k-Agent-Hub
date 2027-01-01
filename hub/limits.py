"""Shared task payload and Git-change limits. No model/management permissions."""
MAX_FILE=8*1024*1024
MAX_TOTAL=16*1024*1024
MAX_FILES=32
LEGACY_GIT_CHANGES=32
MAX_GIT_CHANGES=64

def validate_git_change_limit(value):
    if type(value) is not int or not 1<=value<=MAX_GIT_CHANGES:
        raise ValueError("Invalid Git change limit")
    return value
