#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Works out the hashes of the persisted queries of the Amazon Music web player (see gql.py).

The web player sends its queries by name and by the SHA-256 hash of the printed query (as Apollo Client prints it, with
__typename added to every selection set). The texts of the queries are part of the JavaScript files of the web player,
so the hashes can be worked out from them. The scripts are read one after the other and only what the queries need is
kept, so that a small device is able to do it.

No Kodi modules are used here, so tools/update_hashes.py can run it on any computer.
"""
import copy
import hashlib
import json
import re
from urllib.parse import quote

TOKEN = re.compile(r'''
    (?P<ws>[\s,\ufeff]+|\#[^\n\r]*)
  | (?P<spread>\.\.\.)
  | (?P<punct>[!$&()\[\]{}:=@|])
  | (?P<block>"""(?:\\"""|[^"]|"(?!""))*""")
  | (?P<string>"(?:\\.|[^"\\\n])*")
  | (?P<float>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
  | (?P<name>[_A-Za-z][_0-9A-Za-z]*)
''', re.X)

def tokenize(src):
    pos, out = 0, []
    while pos < len(src):
        m = TOKEN.match(src, pos)
        if not m:
            raise ValueError('bad token at %d: %r' % (pos, src[pos:pos+30]))
        pos = m.end()
        if m.lastgroup != 'ws':
            out.append((m.lastgroup, m.group()))
    return out

class Parser:
    def __init__(self, src):
        self.t, self.i = tokenize(src), 0
    def peek(self, v=None):
        if self.i >= len(self.t): return False
        return self.t[self.i][1] == v if v else True
    def next(self):
        tok = self.t[self.i]; self.i += 1; return tok
    def expect(self, v):
        tok = self.next()
        assert tok[1] == v, (tok, v)
    def skip(self, v):
        if self.peek(v): self.i += 1; return True
        return False
    def name(self):
        k, v = self.next(); assert k == 'name', (k, v); return v
    def document(self):
        defs = []
        while self.peek(): defs.append(self.definition())
        return defs
    def definition(self):
        if self.peek('{'):
            return {'k': 'op', 'op': 'query', 'name': None, 'vars': [], 'dirs': [], 'sel': self.selset()}
        kw = self.name()
        if kw == 'fragment':
            name = self.name(); vs = []
            on = self.name(); assert on == 'on'
            tc = self.name(); dirs = self.directives()
            return {'k': 'frag', 'name': name, 'on': tc, 'dirs': dirs, 'sel': self.selset()}
        name = self.name() if self.t[self.i][0] == 'name' else None
        vs = []
        if self.skip('('):
            while not self.skip(')'):
                self.expect('$'); vn = self.name(); self.expect(':'); ty = self.type()
                dv = self.value(True) if self.skip('=') else None
                vs.append({'name': vn, 'type': ty, 'default': dv, 'dirs': self.directives()})
        return {'k': 'op', 'op': kw, 'name': name, 'vars': vs, 'dirs': self.directives(), 'sel': self.selset()}
    def type(self):
        if self.skip('['):
            t = '[' + self.type() + ']'; self.expect(']')
        else:
            t = self.name()
        return t + '!' if self.skip('!') else t
    def directives(self):
        out = []
        while self.skip('@'):
            n = self.name(); out.append({'name': n, 'args': self.args()})
        return out
    def args(self):
        out = []
        if self.skip('('):
            while not self.skip(')'):
                n = self.name(); self.expect(':'); out.append((n, self.value(False)))
        return out
    def value(self, const):
        k, v = self.next()
        if v == '$': return ('var', self.name())
        if v == '[':
            items = []
            while not self.skip(']'): items.append(self.value(const))
            return ('list', items)
        if v == '{':
            fields = []
            while not self.skip('}'):
                n = self.name(); self.expect(':'); fields.append((n, self.value(const)))
            return ('obj', fields)
        if k == 'float': return ('num', v)
        if k == 'string': return ('str', json.loads(v))
        if k == 'block': return ('block', v[3:-3].replace('\\"""', '"""'))
        return ('name', v)
    def selset(self):
        self.expect('{'); sels = []
        while not self.skip('}'): sels.append(self.selection())
        return sels
    def selection(self):
        if self.skip('...'):
            if self.peek('on') or self.peek('{') or self.peek('@'):
                tc = self.name() and self.name() if self.peek('on') else None
                return {'k': 'inline', 'on': tc, 'dirs': self.directives(), 'sel': self.selset()}
            n = self.name()
            return {'k': 'spread', 'name': n, 'dirs': self.directives()}
        n = self.name(); alias = None
        if self.skip(':'): alias, n = n, self.name()
        a = self.args(); d = self.directives()
        s = self.selset() if self.peek('{') else None
        return {'k': 'field', 'alias': alias, 'name': n, 'args': a, 'dirs': d, 'sel': s}

def pval(v):
    k, x = v
    if k == 'var': return '$' + x
    if k == 'list': return '[' + ', '.join(pval(i) for i in x) + ']'
    if k == 'obj': return '{' + ', '.join('%s: %s' % (n, pval(i)) for n, i in x) + '}'
    if k == 'str': return json.dumps(x, ensure_ascii=False)
    return x

def pdirs(ds):
    return ' '.join('@' + d['name'] + (('(' + ', '.join('%s: %s' % (n, pval(v)) for n, v in d['args']) + ')') if d['args'] else '') for d in ds)

def indent(s): return '  ' + s.replace('\n', '\n  ') if s else s

def psel(sels):
    return '{\n' + indent('\n'.join(psi(s) for s in sels)) + '\n}'

def psi(s):
    if s['k'] == 'spread':
        return ' '.join(x for x in ['...' + s['name'], pdirs(s['dirs'])] if x)
    if s['k'] == 'inline':
        return ' '.join(x for x in ['...', ('on ' + s['on']) if s['on'] else '', pdirs(s['dirs']), psel(s['sel'])] if x)
    prefix = (s['alias'] + ': ' if s['alias'] else '') + s['name']
    line = prefix + ('(' + ', '.join('%s: %s' % (n, pval(v)) for n, v in s['args']) + ')' if s['args'] else '')
    if len(line) > 80:
        line = prefix + '(\n' + indent('\n'.join('%s: %s' % (n, pval(v)) for n, v in s['args'])) + '\n)'
    return ' '.join(x for x in [line, pdirs(s['dirs']), psel(s['sel']) if s['sel'] else ''] if x)

def pdef(d):
    if d['k'] == 'frag':
        return 'fragment %s on %s %s%s' % (d['name'], d['on'], (pdirs(d['dirs']) + ' ') if d['dirs'] else '', psel(d['sel']))
    vs = ''
    if d['vars']:
        vs = '(' + ', '.join('$%s: %s%s%s' % (v['name'], v['type'], (' = ' + pval(v['default'])) if v['default'] else '',
                                             (' ' + pdirs(v['dirs'])) if v['dirs'] else '') for v in d['vars']) + ')'
    if d['op'] == 'query' and not d['name'] and not d['vars'] and not d['dirs']:
        return psel(d['sel'])
    head = ' '.join(x for x in [d['op'], (d['name'] or '') + vs, pdirs(d['dirs'])] if x)
    return head + ' ' + psel(d['sel'])

def pdoc(defs, joiner='\n\n'):
    return joiner.join(pdef(d) for d in defs)

def add_typename(defs):
    """What Apollo Client does to every query before it is sent."""
    def walk(sels, root):
        for s in sels:
            if s['k'] in ('field', 'inline') and s['sel'] is not None:
                walk(s['sel'], False)
        if root: return
        if any(s['k'] == 'field' and s['name'] == '__typename' for s in sels): return
        sels.append({'k': 'field', 'alias': None, 'name': '__typename', 'args': [], 'dirs': [], 'sel': None})
    for d in defs:
        walk(d['sel'], d['k'] == 'op')
    return defs



MODULE = re.compile(r'__d\(function\(')
TAIL = re.compile(r'\},(\d+),\[([\d,]*)\](?:,"[^"]*")?\);\s*$')
GQL = re.compile(r'(?:[,;\s]|const |let |var )(\w+)=\(0,_?r\(d\[(\d+)\]\)\.graphql\)\(')
EXPORT = re.compile(r'Object\.defineProperty\(_?e,"(\w+)",\{enumerable:!0,get:function\(\)\{return (\w+)\}\}\)')
STRING = re.compile(r'"(?:\\.|[^"\\])*"')
TRAILER = re.compile(r'(?:\s*//#[^\n]*)+\s*$')
SCRIPT = re.compile(r'(?:https://[\w.\-]+/[\w.\-/]*?)?_expo/static/js/web/[\w.\-\[\]+@%~]+\.js')
PREFIX = re.compile(r'assetPathPrefix\s*=\s*"(https://[^"]+)"')


def readScript(text, found):
    """
    Adds what the queries need of one script to found: of each module its dependencies, its exports and its documents.
    :param str text:    the script
    :param dict found:  module id -> {'deps': [...], 'exports': {...}, 'docs': {variable: (text, references)}}
    """
    text = TRAILER.sub('', text)  # comments after the last module, e.g. the address of the source map
    starts = [m.start() for m in MODULE.finditer(text)] + [len(text)]
    for a, b in zip(starts, starts[1:]):
        body = text[a:b].rstrip()
        tail = TAIL.search(body)
        if not tail:
            continue
        module = {'deps': [int(x) for x in tail.group(2).split(',') if x], 'exports': dict(EXPORT.findall(body)), 'docs': {}}
        for g in GQL.finditer(body):
            s = STRING.match(body, g.end())
            if not s:
                continue
            end, refs = s.end(), []
            if body[end] == ',':
                lst = re.match(r',\[((?:[^\[\]]|\[[^\]]*\])*)\]\)', body[end:])
                for item in (lst.group(1).split(',') if lst else []):
                    item = item.strip()
                    r = re.fullmatch(r'_?r\(d\[(\d+)\]\)\.(\w+)', item)
                    if r:
                        refs.append(('ext', int(r.group(1)), r.group(2)))
                    elif item:
                        refs.append(('loc', item))
            module['docs'][g.group(1)] = (json.loads(s.group()), refs)
        if module['docs'] or module['exports']:
            found[int(tail.group(1))] = module


def definitions(mid, var, found, seen):
    """The definitions of a document followed by those of its fragments (each fragment's own come after it)"""
    if (mid, var) in seen:
        return []
    seen.add((mid, var))
    module = found[mid]
    text, refs = module['docs'][var]
    result = Parser(text).document()
    for r in refs:
        if r[0] == 'ext':
            dep = module['deps'][r[1]]
            result.extend(definitions(dep, found[dep]['exports'][r[2]], found, seen))
        else:
            result.extend(definitions(mid, r[1], found, seen))
    return result


def compute(found):
    """
    :param dict found:  as readScript fills it
    :return: ({query name: hash}, [what could not be worked out])
    """
    hashes, failed, names = {}, [], {}
    for mid, module in found.items():
        for var, (text, refs) in module['docs'].items():
            m = re.match(r'\s*(query|mutation)\s+(\w+)', text)
            if m:
                names.setdefault(m.group(2), []).append((mid, var))
    for name, keys in sorted(names.items()):
        results = set()
        for mid, var in keys:
            try:
                defs = definitions(mid, var, found, set())
                add_typename(defs)
                results.add(hashlib.sha256(pdoc(defs).encode()).hexdigest())
            except (KeyError, IndexError, ValueError, AssertionError) as e:
                failed.append('{}: {!r}'.format(name, e))
        if len(results) == 1:
            hashes[name] = results.pop()
        elif results:
            failed.append('{}: {} different texts'.format(name, len(results)))
    return hashes, failed


def scriptsOf(text, prefix):
    """
    The addresses of the scripts a page or script names. The page names them with their whole address; the scripts
    name the others by the path below the folder of the release only, which the page tells as assetPathPrefix.
    :param str prefix:  folder of the release, e.g. https://d5fx445wy2wpk.cloudfront.net/release/web-hornet/1.207.15-b00a34d
    """
    return {found if found.startswith('https://') else '{}/{}'.format(prefix.rstrip('/'), found) for found in SCRIPT.findall(text)}


def fromSite(fetch, site, found, progress=None, errors=None, pause=None):
    """
    Reads the scripts of the web player as the start page of the site names them, and every script they name.
    A script that cannot be fetched is noted in errors and left out; the others are still read.
    :param fetch:       function(url) -> text, raises if the page cannot be fetched
    :param str site:    e.g. https://music.amazon.de
    :param dict found:  filled as readScript does
    :param progress:    function(done, known) -> bool, False stops
    :param list errors: gets a line for each script that could not be fetched
    :param pause:       function(seconds), waits before the page is asked again if it names no scripts
    :return: number of scripts read
    """
    for attempt in range(3):
        page = fetch(site)
        prefix = PREFIX.search(page)
        prefix = prefix.group(1) if prefix else site
        todo = scriptsOf(page, prefix)
        if todo:
            break
        if errors is not None:
            errors.append('Try {}: the page ({} characters, release folder {}) names no scripts, it begins {!r} and ends {!r}'.format(
                attempt + 1, len(page), 'known' if PREFIX.search(page) else 'unknown', page[:120], page[-200:]))
        if pause:
            pause(2)
    done, read = set(), 0
    while todo:
        if progress and not progress(len(done), len(done) + len(todo)):
            if errors is not None:
                errors.append('Stopped after {} scripts, {} were still to read'.format(len(done), len(todo)))
            break
        url = todo.pop()
        done.add(url)
        try:
            text = fetch(quote(url, safe=':/%'))
        except Exception as e:  # one missing script must not stop the others
            if errors is not None:
                errors.append('{}: {}'.format(url, e))
            continue
        read += 1
        readScript(text, found)
        todo |= scriptsOf(text, prefix) - done
    return read
