import hmac

from flask import g, request, make_response, jsonify
from functools import wraps

from changedetectionio import permissions


# Simple API auth key comparison
# @todo - Maybe short lived token in the future?

def check_token(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        datastore = args[0].datastore
        g.api_user_id = None

        if permissions.multi_user_enabled(datastore):
            account = permissions.authenticate_api_key(datastore, request.headers.get('x-api-key'))
            if not account:
                return make_response(jsonify("Invalid access - API key invalid."), 403)
            g.api_user_id = account['id']
            return f(*args, **kwargs)

        config_api_token_enabled = datastore.data['settings']['application'].get('api_access_token_enabled')
        config_api_token = datastore.data['settings']['application'].get('api_access_token')

        # config_api_token_enabled - a UI option in settings if access should obey the key or not
        if config_api_token_enabled:
            # Constant-time, so how long the comparison takes says nothing about how much of the key matched
            given_api_token = request.headers.get('x-api-key')
            # The instance-wide key remains an administrator token for backward compatibility.
            if given_api_token is None or config_api_token is None:
                key_matches = given_api_token == config_api_token
            else:
                key_matches = hmac.compare_digest(str(given_api_token).encode('utf-8'), str(config_api_token).encode('utf-8'))
            if not key_matches:
                return make_response(
                    jsonify("Invalid access - API key invalid."), 403
                )

        return f(*args, **kwargs)

    return decorated
