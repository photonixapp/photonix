import pytest

from .factories import LibraryUserFactory
from .utils import get_graphql_content


QUERY = 'query { environment { firstRun mapTilesUrl mapTilesAttribution } }'

CASES = {
    'default': ('', ''),
    'style': ('https://tiles.example.test/style.json', '<a href="https://example.test">Example</a>'),
    'raster': ('https://tiles.example.test/{z}/{x}/{y}.png', 'Example tiles'),
}


@pytest.mark.parametrize('first_run', [True, False])
@pytest.mark.parametrize('url,attribution', CASES.values(), ids=CASES.keys())
def test_environment_map_tiles(db, api_client, settings, first_run, url, attribution):
    # The environment query returns from a different branch once set up is done
    if not first_run:
        LibraryUserFactory()
    settings.MAP_TILES_URL = url
    settings.MAP_TILES_ATTRIBUTION = attribution

    data = get_graphql_content(api_client.post_graphql(QUERY))['data']['environment']

    assert data == {'firstRun': first_run, 'mapTilesUrl': url, 'mapTilesAttribution': attribution}
