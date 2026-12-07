import logging

import requests

from py.utils import getCountryFromCoordinates

logger = logging.getLogger(__name__)

photonInstances = {
    "trainlog": "https://photon.srv.trainlog.me",
}


def photonRequestSingle(instance, endpoint, params, *, timeout=5):
    url = photonInstances[instance]
    endpoint = endpoint.lstrip("/")
    resp = requests.get(f"{url}/{endpoint}", params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def country_at(lat, lng, geocoded):
    """The country code by Trainlog's own shapes: geocoders count territories (Sark, Réunion,
    Hong Kong...) as the country they belong to. Theirs, `geocoded`, where no shape is."""
    code = getCountryFromCoordinates(lat, lng)["countryCode"]
    return geocoded if code == "UN" else code


def photonRequest(endpoint, params, *, timeout=5):
    for instance in photonInstances.keys():
        try:
            response_json = photonRequestSingle(
                instance, endpoint, params, timeout=timeout
            )
            for feature in response_json.get("features") or []:
                lng, lat = feature["geometry"]["coordinates"]
                props = feature["properties"]
                props["countrycode"] = country_at(lat, lng, props.get("countrycode") or "")
            return response_json
        except Exception as e:
            logger.debug(f"Photon request failed: {e}")
            continue
    return None
