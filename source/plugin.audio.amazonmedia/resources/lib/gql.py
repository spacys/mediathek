#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
The GraphQL interface of the Amazon Music web player (gql.music.amazon.<tld>).

The web player sends no query text, only the name of a query, its variables and the
SHA-256 hash of the query it was built with. The hashes below were recorded from the web
player 1.0.11818.0 in November 2026; the one of playlistDetail stayed the same through an
update of the web player. A hash is the SHA-256 of the printed query document, so the server only knows the queries
its own web player was built with; should Amazon change one, its hash is no longer known
(PersistedQueryNotFound) and the list shows the error.

What a query answers is turned here into the item data the rest of the add-on knows
(see AMitem.setData), so the lists are built the same way whichever interface answered.
"""

import json
import os
import re
import time
import uuid
import requests
import xbmc

from resources.lib.amzcall import AMcall
from resources.lib import hashes


class GqlError(Exception):
    """A GraphQL query did not answer what the add-on can use"""


class AMgql( AMcall ):
    URL = 'https://gql.music.amazon.{}/'
    # The hashes of the queries are those of the web player the customer meets: they are worked out from its scripts
    # by hashes.py after the sign-in and kept in the data folder (hashes.json), none is built in.
    storedHashes = None
    # The application id of the web player, the same for every customer
    API_KEY = 'amzn1.application.4ff5579ca2e3407aba989a1f5dbdaf69'
    # The queries of the web player the add-on asks
    QUERIES = ('ArtistSummary', 'ChronologicalAlbumsPage', 'AlbumDetailPage', 'playlistDetail', 'LibraryHomePage',
               'LikedSongsPage', 'LikedAlbumsPage', 'LibraryArtistsPage', 'MusicHomePage', 'RecommenderSeeMorePage',
               'SpecSearchSeeMorePage', 'FollowedPlaylistsPagePage', 'genreCollections', 'getStations',
               'CreateRemoteQueue', 'LibraryPurchasedPageQuery')
    # What the search answers to "show all", by kind
    SEARCH_TYPES = {'Songs': 'track', 'Albums': 'album', 'PlayLists': 'playlist', 'Artists': 'artist'}
    MORE_PAGE = 30
    SEE_MORE_PAGE = 20
    FOLLOWED_PAGE = 100
    HOME_SHELF_ITEMS = 15
    GENRE_SHELVES, GENRE_SHELF_ITEMS = 20, 10
    STATIONS = 20
    # The list the web player opens for its radio stations
    STATIONS_LIST = 'uri:///recommendations/browse-home/07d6c6c9-0351-445f-be19-d1b254e39523'
    # The web player asks for no more than ten songs after the first of a station
    STATION_SONGS = 10
    # Page sizes as the web player asks for them
    SONGS_PAGE, ALBUMS_PAGE, ARTISTS_PAGE, RELEASES_PAGE = 50, 30, 30, 20
    PLAYLIST_TRACKS = 500
    PLAYLISTS = 50
    TOP_TRACKS = 25
    # The station the library page of the web player asks about along with it
    MY_SOUNDTRACK = 'A1ESXGJW9GSMCX'

    def query( self, name, variables ):
        """
        Ask one query of the web player
        :param str name:        name of the query, one of QUERIES
        :param dict variables:  its variables
        :return: the data of the answer
        :raises GqlError: Amazon answered with an error or without data
        """
        if not self.signedIn:
            self.credentials = self.load()
            self.signedIn = True
        body = json.dumps({
            'operationName':    name,
            'variables':        variables,
            'extensions':       {'persistedQuery': {'version': 1, 'sha256Hash': self.hashOf(name)}}
        })
        url = self.URL.format( self.credentials.USERTLD )
        resp = requests.post( url=url, headers=self.gqlHeaders(), data=body,
                              cookies=self.credentials.COOKIE, timeout=self.TIMEOUT )
        if resp.status_code in (401, 403) and self.renewTokens():
            resp = requests.post( url=url, headers=self.gqlHeaders(), data=body,
                                  cookies=self.credentials.COOKIE, timeout=self.TIMEOUT )
        if self.G['logging']:
            self.log('GraphQL {}: {} {}'.format(name, resp.status_code, resp.reason))
            self.log(resp.text)
        try:
            answer = json.loads(resp.text)
        except ValueError:
            raise GqlError('{} answered {} without JSON'.format(name, resp.status_code))
        errors = [str(e.get('message', e))[:200] for e in answer.get('errors') or []]
        # Amazon answers 294 when part of a page is missing (a playlist of a shelf that is gone) and still sends the rest.
        if resp.status_code >= 400 or not answer.get('data'):
            raise GqlError('{} answered {}: {}'.format(name, resp.status_code, '; '.join(errors) or resp.text[:200]))
        if errors:
            # Part of the answer may be missing; what is there is used.
            self.log('GraphQL {} answered with errors: {}'.format(name, '; '.join(errors)), xbmc.LOGWARNING)
        return answer['data']

    def hashOf( self, name ):
        """The hash of a query as worked out from the scripts of the web player"""
        if AMgql.storedHashes is None:
            AMgql.storedHashes = {}
            try:
                with open(self.dataFile('hashes.json'), encoding='utf-8') as file:
                    AMgql.storedHashes = self.validHashes(json.load(file))
            except (OSError, ValueError):
                pass
        if name not in AMgql.storedHashes:
            raise GqlError('The hash of {} is not known, use the setting "Update query hashes"'.format(name))
        return AMgql.storedHashes[name]

    def haveHashes( self ):
        """Whether an update of the hashes found any, whichever queries they are for"""
        try:
            self.hashOf('')
        except GqlError:
            pass
        return bool(AMgql.storedHashes)

    @classmethod
    def validHashes( cls, found ):
        """Of what was found only the hashes of the queries the add-on asks, and only if they look like hashes"""
        if not isinstance(found, dict):
            return {}
        return {n: h for n, h in found.items() if n in cls.QUERIES and isinstance(h, str) and re.fullmatch(r'[0-9a-f]{64}', h)}

    def refreshHashes( self, tld, progress=None ):
        """
        Work the hashes out from the scripts of the web player and keep them (the user's own update, see hashes.py).
        :param str tld:     top level domain of the customer's Amazon site
        :param progress:    function(done, known) -> bool, False stops
        :return: (hashes that changed, queries of the add-on the scripts do not tell, scripts read), None if stopped
        """
        def fetch( url ):
            answer = requests.get(url, timeout=(10, 60), headers={
                'User-Agent': self.userAgent, 'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Language': (self.credentials.LOCALE or 'de_DE').replace('_', '-') + ',en;q=0.8'})
            if answer.status_code != 200:
                raise GqlError('HTTP {} for {}'.format(answer.status_code, url))
            return answer.text
        found, errors = {}, []
        count = hashes.fromSite(fetch, 'https://music.amazon.{}'.format(tld), found,
                                lambda done, known: progress(done, known) if progress else True, errors, time.sleep)
        for e in errors:
            self.log('Script of the web player not read: {}'.format(e), xbmc.LOGWARNING)
        self.log('{} scripts of the web player read, {} of their modules hold queries'.format(count, len(found)))
        worked, failed = hashes.compute(found)
        for f in failed:
            self.log('Hash not worked out: {}'.format(f), xbmc.LOGWARNING)
        new = self.validHashes(worked)
        missing = sorted(n for n in self.QUERIES if n not in new)
        if not new:
            return None
        self.haveHashes()
        known = AMgql.storedHashes
        changed = sorted(n for n in new if new[n] != known.get(n))
        kept = {n: known[n] for n in missing if n in known}
        kept.update(new)
        os.makedirs(self.G['addonUDatFo'], exist_ok=True)
        with open(self.dataFile('hashes.json'), 'w', encoding='utf-8') as file:
            json.dump(kept, file)
        AMgql.storedHashes = kept
        return changed, missing, count

    def gqlHeaders( self ):
        """
        The headers the web player sends to its GraphQL interface. It signs in by the cookies.
        """
        language = (self.credentials.LOCALE or 'de_DE').replace('_', '-')
        site = self.musicURL.format( self.credentials.USERTLD )
        return {
            'Content-Type':                     'application/json',
            'Accept':                           'application/graphql-response+json, application/json',
            'x-api-key':                        self.API_KEY,
            'x-amzn-device-id':                 self.credentials.DEVICEID,
            'x-amzn-device-type':               self.credentials.DEVICETYPE,
            'x-amzn-session-id':                self.sessionId(),
            'music-territory':                  self.credentials.MUSICTERRITORY,
            'X-AMZN-CLIENT-SUBSCRIPTION-TIER':  self.credentials.ACCESSTYPE or 'PRIME',
            'x-amzn-feature-flags':             'api-cache',
            'csrf-token':                       self.credentials.CSRF_TOKEN,
            'csrf-rnd':                         self.credentials.CSRF_RND,
            'csrf-ts':                          self.credentials.CSRF_TS,
            'Content-Language':                 language,
            'Accept-Language':                  language,
            'Origin':                           site,
            'Referer':                          site + '/',
            'User-Agent':                       self.userAgent
        }

    def sessionId( self ):
        """
        The session the web player names: the one of its session-id cookie
        """
        for cookie in self.credentials.COOKIE:
            if cookie.name == 'session-id':
                return cookie.value
        return ''

    # The queries, each with the variables the web player sends

    def artistAlbums( self, asin, cursor=None ):
        """The albums of an artist, newest first, and the cursor of the next page"""
        variables = {'id': asin, 'firstLimit': self.RELEASES_PAGE, 'isAuthenticated': True}
        if cursor:
            variables['afterCursor'] = cursor
        releases = self.query('ChronologicalAlbumsPage', variables)['artist']['releases']
        return nodes(releases), nextCursor(releases)

    def artistTracks( self, asin ):
        """The most popular songs of an artist"""
        variables = {
            'id': asin, 'limit': self.TOP_TRACKS, 'isAuthenticated': True, 'includeMerch': False,
            'includeVideos': False, 'audiobooksEnabled': True, 'merchEnabled': False,
            'categoryInEntityUnionEnabled': False
        }
        for key, part in (('latestSongsId', 'latest-songs'), ('appearsOnId', 'collaborated-songs'),
                          ('highlightsId', 'highlights'), ('relatedPlaylistsId', 'related-playlists'),
                          ('relatedPodcastsId', 'related-podcasts'), ('topAlbumsId', 'top-albums'),
                          ('relatedArtistsId', 'related-artists'), ('relatedStationsId', 'related-stations'),
                          ('allAccessSongsId', 'all-access-songs')):
            variables[key] = 'uri:///artist/{}/{}'.format(asin, part)
        return nodes(self.query('ArtistSummary', variables)['artist']['tracks'])

    def album( self, asin ):
        """An album with its songs, None if the catalogue has no album of that id"""
        return self.query('AlbumDetailPage', {
            'id': asin, 'isAuthenticated': True, 'includeMerch': False, 'includeAlbumAbout': False,
            'includePurchaseOptions': False, 'includePreorderMessage': False
        }).get('album')

    def playlist( self, asin ):
        """A playlist with its songs, None if there is none of that id"""
        return self.query('playlistDetail', {
            'id': asin, 'firstLimit': self.PLAYLIST_TRACKS, 'isAuthenticated': True, 'includeCollaborators': False, 'includePurchaseOptions': False
        }).get('playlist')

    def searchMore( self, kind, text, cursor=None ):
        """The results of a search, and the cursor of the next page"""
        variables = {
            'searchText': text, 'specType': self.SEARCH_TYPES[kind], 'firstLimit': self.MORE_PAGE,
            'isAuthenticated': True, 'audiobooksEnabled': True, 'merchEnabled': False,
            'categoryInEntityUnionEnabled': False
        }
        if cursor:
            variables['afterCursor'] = cursor
        results = (self.query('SpecSearchSeeMorePage', variables).get('specificationSearch') or {}).get('result') or []
        return (nodes(results[0]), nextCursor(results[0])) if results else ([], None)

    def recommender( self, rid, cursor=None ):
        """
        The entries of a list of recommendations, charts or new releases, and the cursor of the next page
        :param str rid: id of the list, for instance uri:///popular/top-albums
        """
        variables = {
            'id': rid, 'firstLimit': self.SEE_MORE_PAGE, 'isAuthenticated': True, 'audiobooksEnabled': True,
            'merchEnabled': False, 'categoryInEntityUnionEnabled': True
        }
        if cursor:
            variables['afterCursor'] = cursor
        edges = ((self.query('RecommenderSeeMorePage', variables).get('recommender') or {}).get('edges') or [])
        content = ((edges[0] or {}).get('node') or {}).get('recommendedContent') if edges else None
        return nodes(content), nextCursor(content)

    def homePage( self ):
        """The music start page of the web player: the shelves of recommendations and the genres"""
        return self.query('MusicHomePage', {
            'firstLimit': 5, 'recommenderItemLimit': self.HOME_SHELF_ITEMS, 'type': 'music-home',
            'topRecommenderId': 'musicTopOneRecommender', 'isAuthenticated': True, 'audiobooksEnabled': True,
            'merchEnabled': False, 'categoryInEntityUnionEnabled': False, 'paginating': False
        })

    def homeRecommendations( self ):
        """The entries of the shelves of the music start page"""
        shelves = nodes((self.homePage().get('browse') or {}).get('recommendationConnection'))
        return [nodes(shelf.get('recommendedContent')) for shelf in shelves]

    def genres( self ):
        """The genres, moods and activities the start page lists"""
        found, seen = [], set()
        for group in self.homePage().get('genres') or []:
            for node in nodes((group or {}).get('recommendedContent')):
                # The groups hold links to the charts, the playlists and the radio too.
                if '/genres/' in (node.get('url') or '') and node['id'] not in seen:
                    seen.add(node['id'])
                    found.append(node)
        return found

    def genreShelves( self, gid, cursor=None ):
        """The shelves of a genre, each with its name, and the cursor of the next page"""
        variables = {
            'type': 'category', 'firstLimit': self.GENRE_SHELVES, 'itemLimit': self.GENRE_SHELF_ITEMS, 'targets': [gid],
            'isAuthenticated': True, 'audiobooksEnabled': False, 'merchEnabled': False, 'categoryInEntityUnionEnabled': False
        }
        if cursor:
            variables['afterCursor'] = cursor
        connection = (self.query('genreCollections', variables).get('recommendationCollection') or {}).get('recommendationConnection')
        return [shelf for shelf in nodes(connection) if nodes(shelf.get('recommendedContent'))], nextCursor(connection)

    def stations( self ):
        """
        The radio stations: the list of stations the web player shows under "radio stations", with the
        older query for the stations of the customer as a fall back
        """
        try:
            found, cursor = [], None
            for _ in range(3):
                page, cursor = self.recommender(self.STATIONS_LIST, cursor)
                found.extend(n for n in page if n.get('__typename', 'Station') == 'Station')
                if not cursor:
                    break
            if found:
                return found
        except GqlError as e:
            self.log('Station list: {}'.format(e), xbmc.LOGWARNING)
        data = self.query('getStations', {'limit': self.STATIONS})
        found, seen = [], set()
        for connection in ((data.get('user') or {}).get('topStations'), data.get('topStations')):
            for node in nodes(connection):
                if node['id'] not in seen:
                    seen.add(node['id'])
                    found.append(node)
        return found

    def stationSongs( self, sid ):
        """
        The first songs of a queue of a radio station. Every call starts a new queue, with songs of its own.
        :param str sid: id of the station
        """
        data = self.query('CreateRemoteQueue', {
            'id': 'mrn:1.0:catalog:station:key:' + sid, 'containerIds': [], 'nextLimit': self.STATION_SONGS,
            'queueId': str(uuid.uuid4()), 'drmType': 'WIDEVINE', 'format': 'ENCRYPTED_OPUS_FLAC',
            'audioCapability': ['HI_RES', 'HI_FI', 'STD_RES']
        })
        queue = (data.get('createQueue') or {}).get('queue') or {}
        return nodes(queue.get('current')) + nodes(queue.get('next'))

    def followedPlaylists( self, cursor=None ):
        """The playlists the customer follows and the cursor of the next page"""
        variables = {'firstLimit': self.FOLLOWED_PAGE}
        if cursor:
            variables['afterCursor'] = cursor
        connection = (self.query('FollowedPlaylistsPagePage', variables).get('user') or {}).get('followedPlaylists')
        return nodes(connection), nextCursor(connection)

    def libraryPlaylists( self ):
        """The playlists of the customer and those followed"""
        user = self.query('LibraryHomePage', {
            'isAuthenticated': True, 'limit': self.PLAYLISTS, 'mySoundtrackStationAsin': self.MY_SOUNDTRACK
        })['user']
        return nodes(user.get('playlists')), nodes(user.get('followedPlaylists'))

    def libraryPage( self, kind, cursor=None ):
        """
        A page of the library and the cursor of the next one
        :param str kind: songs, purchased, albums or artists
        """
        name, field, size, extra = {
            'songs':        ('LikedSongsPage', 'tracks', self.SONGS_PAGE, {'sortBy': 'name'}),
            'purchased':    ('LibraryPurchasedPageQuery', 'purchased', self.SONGS_PAGE, {}),
            'albums':       ('LikedAlbumsPage', 'likedAlbums', self.ALBUMS_PAGE, {}),
            'artists':      ('LibraryArtistsPage', 'likedArtists', self.ARTISTS_PAGE, {})
        }[kind]
        variables = dict({'firstLimit': size, 'isAuthenticated': True}, **extra)
        if cursor:
            variables['afterCursor'] = cursor
        connection = self.query(name, variables)['user'][field]
        return nodes(connection), nextCursor(connection)


def nodes( connection ):
    """The entries of a connection, without the empty ones Amazon hands over for songs it no longer has"""
    return [edge['node'] for edge in (connection or {}).get('edges') or [] if edge and edge.get('node')]


def nextCursor( connection ):
    """The cursor of the next page, None on the last one"""
    page = (connection or {}).get('pageInfo') or {}
    return page.get('token') or page.get('endCursor') if page.get('hasNextPage') else None


def image( item, prefer=('PRIMARY', None) ):
    """The address of the image of the preferred type, else of the first"""
    images = [i for i in item.get('images') or [] if i and i.get('url')]
    for kind in prefer:
        for i in images:
            if i.get('imageType') == kind:
                return i['url']
    return images[0]['url'] if images else None


def artists( item ):
    """The names of the primary artists, else of all who took part"""
    edges = [e for e in ((item.get('contributingArtists') or {}).get('edges') or []) if e and e.get('node')]
    primary = [e['node']['name'] for e in edges if e.get('role') == 'PRIMARY'] or [e['node']['name'] for e in edges]
    if primary:
        return ', '.join(primary)
    return (item.get('album') or {}).get('artistNames')


def track( node, album=None ):
    """
    A song as the item data of the add-on
    :param dict album: the album the song is listed in, for its title, cover and year
    """
    purchase = node.get('purchaseContext') or {}
    item = {
        'asin':         node['id'],
        'title':        node.get('title') or node.get('shortTitle'),
        'duration':     node.get('duration'),
        'artistName':   artists(node) or (artists(album) if album else None),
        'albumName':    (node.get('album') or {}).get('shortTitle') or (album or {}).get('title'),
        'image':        image(node) or (image(album) if album else None),
        # Amazon streams its catalogue to a Prime account as to a subscription.
        'isPrime':      True,
        'purchased':    bool(purchase.get('isPurchased'))
    }
    if node.get('trackNumber') is not None:
        item['trackNum'] = node['trackNumber']
    if purchase.get('isPurchased') and purchase.get('id'):
        # The id of the song in the library: what was bought is streamed without DRM.
        item['objectId'] = purchase['id']
    if album and album.get('releaseDate'):
        item['albumReleaseDate'] = album['releaseDate']
    return dropNone(item)


def album( node ):
    """An album as the item data of the add-on"""
    item = {
        'asin':         node['id'],
        'title':        node.get('title') or node.get('shortTitle'),
        'artistName':   artists(node),
        'image':        image(node),
        'trackCount':   node.get('trackCount'),
        'duration':     node.get('duration'),
        'albumReleaseDate': node.get('releaseDate'),
        'isPrime':      True
    }
    return dropNone(item)


def playlist( node ):
    """A playlist as the item data of the add-on"""
    item = {
        'asin':         node['id'],
        'title':        node.get('title'),
        'image':        image(node),
        'trackCount':   node.get('trackCount'),
        'duration':     node.get('duration'),
        'isPrime':      True
    }
    curator = (node.get('curator') or {}).get('name')
    if curator:
        item['artistName'] = curator
    return dropNone(item)


def artist( node ):
    """An artist as the item data of the add-on"""
    item = {
        'asin':         node['id'],
        'title':        node.get('name'),
        'image':        image(node, ('PRIMARY', 'BACKGROUND', None)),
        'bannerImage':  image(node, ('BACKGROUND',)) if any(i.get('imageType') == 'BACKGROUND' for i in node.get('images') or [] if i) else None,
        'isPrime':      True
    }
    return dropNone(item)


def dropNone( item ):
    return {k: v for k, v in item.items() if v is not None}
