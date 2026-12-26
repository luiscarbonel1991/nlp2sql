"""The column check on every form where a word that is not a column stands next to one.

``{column}`` marks each place where a column can stand. The servers accept every form as it is
written, and refuse it for an unknown column when any one of the marked names is misspelt:
checked with EXPLAIN on PostgreSQL 16, and on MySQL 8.4 and MariaDB 11.4, where a few forms
are of one of the two only.
"""

import re

import pytest

from nlp2sql.adapters.regex_query_validator import RegexQueryValidator
from nlp2sql.core.entities import DatabaseType
from nlp2sql.ports.schema_repository import TableInfo

COLUMNS = {
    "invoices": [
        *("invoice_id", "client_id", "net_total", "tax_total", "issued_on", "due_date", "paid_at", "is_paid"),
        *("state_name", "payload", "row_no", "document_xml", "tag_list", "notes"),
    ],
    "clients": [
        *("client_id", "full_name", "email", "country", "time_zone", "signup_date", "last_login", "level_no"),
    ],
}

# On the three servers: a query with its own WITH where a table can be, and more than one window right after FROM
NESTED = [
    "SELECT {email}, t.spent FROM (WITH paid AS (SELECT {client_id} buyer, {net_total} AS spent FROM invoices"
    " WHERE {is_paid}) SELECT buyer, spent FROM paid) t JOIN clients c ON c.{client_id} = t.buyer",
    "SELECT {country}, t.spent FROM clients c JOIN (WITH paid AS (SELECT {client_id} buyer, {net_total} spent"
    " FROM invoices), top AS (SELECT buyer, spent FROM paid) SELECT * FROM top) t ON c.{client_id} = t.buyer",
    "SELECT {email}, t.bills FROM clients c, LATERAL (WITH own AS (SELECT {notes} FROM invoices i"
    " WHERE i.{client_id} = c.{client_id}) SELECT COUNT(*) bills FROM own) t",
    "SELECT t.step FROM (WITH RECURSIVE steps(step, land) AS (SELECT {level_no}, {country} FROM clients UNION ALL"
    " SELECT step + 1, land FROM steps WHERE step < 5) SELECT step FROM steps) t",
    "SELECT RANK() OVER by_day place, SUM({net_total}) OVER by_state spent FROM invoices"
    " WINDOW by_day AS (ORDER BY {issued_on}), by_state AS (PARTITION BY {state_name})",
    "SELECT RANK() OVER a, RANK() OVER b, RANK() OVER c FROM invoices i JOIN clients ON i.{notes} = {email}"
    " WINDOW a AS (ORDER BY {issued_on}), b AS (ORDER BY {due_date}), c AS (PARTITION BY {country})",
]

POSTGRES = [
    # Functions with words between their arguments
    "SELECT SUBSTRING({email} FROM '@(.*)$') FROM clients",
    "SELECT SUBSTRING({email} FROM {client_id} FOR {level_no}) part FROM clients",
    "SELECT SUBSTRING({email} FOR {level_no}), SUBSTRING({email}, {level_no}) FROM clients",
    "SELECT SUBSTRING({email} SIMILAR {full_name} ESCAPE {country}) FROM clients",
    "SELECT POSITION({country} IN {email}) place FROM clients",
    "SELECT OVERLAY({email} PLACING {country} FROM {client_id} FOR {level_no}) hidden FROM clients",
    "SELECT TRIM({email}), TRIM(FROM {email}), TRIM({country} FROM {email}) FROM clients",
    "SELECT TRIM(BOTH FROM {email}), TRIM(BOTH {country} FROM {email}) short FROM clients",
    "SELECT TRIM(LEADING 'x' FROM {email}), TRIM(TRAILING {country} FROM {email}) FROM clients",
    "SELECT EXTRACT(isoyear FROM {issued_on}), EXTRACT('dow' FROM {due_date}) weekday FROM invoices",
    "SELECT EXTRACT(epoch FROM {paid_at} - {issued_on}) / 3600 hours FROM invoices",
    "SELECT NORMALIZE({full_name}, NFKC), {email} IS NORMALIZED, {country} IS NOT NFC NORMALIZED plain FROM clients",
    'SELECT COLLATION FOR ({email}), {email} COLLATE "C" sorted, {country} COLLATE pg_catalog."C" FROM clients',
    "SELECT make_interval(days => {row_no}, hours := {invoice_id}) FROM invoices",
    "SELECT CONCAT(VARIADIC {tag_list}), FORMAT('%s %s', VARIADIC ARRAY[{state_name}, {notes}]) FROM invoices",
    "SELECT COALESCE({notes}, {state_name}), NULLIF({notes}, ''), GREATEST({net_total}, {tax_total}) FROM invoices",
    # Types
    "SELECT CAST({net_total} AS double precision), CAST({notes} AS character varying(5)) code FROM invoices",
    "SELECT CAST({paid_at} AS timestamp(3) with time zone) moment, CAST({row_no}::bit(8) AS bit varying) FROM invoices"
    " WHERE {is_paid}",
    "SELECT {net_total}::double precision amount, {notes}::character varying(5) code FROM invoices",
    "SELECT {paid_at}::date, time '10:00' - {paid_at}::time clock, {tag_list}<@{tag_list} inside FROM invoices",
    "SELECT {paid_at}::timestamp with time zone moment, {paid_at}::time without time zone clock FROM invoices",
    "SELECT ({paid_at} - {issued_on})::interval day to second(3) taken, {tag_list}::text[] tags FROM invoices",
    "SELECT {notes}::pg_catalog.text words, {tag_list}::varchar(9) array codes, {row_no}::int::text FROM invoices",
    "SELECT timestamp with time zone '2025-01-01' - {paid_at}, time '10:00' + {issued_on} FROM invoices",
    "SELECT double precision '5' * {net_total}, inet '10.0.0.1' address, bit '1' flag, {notes} FROM invoices",
    "SELECT {issued_on} + INTERVAL '1 day' * {row_no}, {paid_at} - INTERVAL '1' DAY yesterday FROM invoices",
    "SELECT {paid_at} + INTERVAL '1 2' DAY TO HOUR later, {paid_at} + INTERVAL(3) '5 sec' soon FROM invoices",
    "SELECT {last_login} AT TIME ZONE {time_zone} FROM clients",
    "SELECT {last_login}::timestamp without time zone AT TIME ZONE {time_zone} FROM clients",
    "SELECT date 'today' - {issued_on} days, time 'allballs' clock, {notes} FROM invoices",
    "SELECT CONVERT({notes}::bytea, {state_name}, 'UTF8') raw FROM invoices",
    "SELECT ({last_login} AT TIME ZONE 'UTC') AT TIME ZONE {time_zone} local_time, {email} FROM clients",
    "SELECT DATE_TRUNC('day', {last_login} AT TIME ZONE {time_zone}) FROM clients WHERE {last_login} < now()",
    # XML
    "SELECT xmlelement(name client, xmlattributes({email} AS address, {country}), {full_name}) FROM clients",
    "SELECT xmlforest({email}, {country} AS place), xmlpi(name php, {full_name}) FROM clients",
    "SELECT xmlparse(document {notes} strip whitespace) lean, {state_name} FROM invoices",
    "SELECT xmlparse(document {notes} preserve whitespace), xmlparse(content {state_name}) piece FROM invoices",
    "SELECT xmlserialize(content {document_xml} AS text indent), xmlserialize(document {document_xml} AS text)"
    " FROM invoices",
    "SELECT xmlroot({document_xml}, version {notes}, standalone yes) FROM invoices",
    "SELECT xmlroot({document_xml}, version no value, standalone no value) FROM invoices",
    "SELECT xmlexists({notes} PASSING BY REF {document_xml}), xmlexists('//a' PASSING {document_xml} BY VALUE)"
    " FROM invoices",
    "SELECT x.label, {notes} FROM invoices, xmltable(xmlnamespaces('http://x' AS ns, DEFAULT 'http://y'),"
    " '/r/a' PASSING {document_xml} COLUMNS label text PATH 'ns:a') x",
    "SELECT xmlagg({document_xml} ORDER BY {row_no}) pages, MAX({notes}) FROM invoices",
    "SELECT {document_xml} IS DOCUMENT, {document_xml} IS NOT DOCUMENT broken FROM invoices",
    "SELECT x.label, place, extra, {notes} FROM invoices, xmltable('/r/a' PASSING BY REF {document_xml} COLUMNS"
    " place FOR ORDINALITY, label character varying(9) PATH {notes} DEFAULT {state_name} NOT NULL, extra xml) x",
    # JSON
    "SELECT json_object({state_name} VALUE {payload} FORMAT JSON, 'b' VALUE {notes}) FROM invoices",
    "SELECT json_object('a' : {notes}, {state_name}:{row_no} ABSENT ON NULL WITH UNIQUE KEYS RETURNING jsonb) packed"
    " FROM invoices",
    "SELECT json_object('a' VALUE -{row_no}, 'b' VALUE +{client_id}) FROM invoices",
    "SELECT json_array({notes}, {row_no} NULL ON NULL RETURNING bytea FORMAT JSON ENCODING UTF8) FROM invoices",
    "SELECT json_array(SELECT {email} FROM clients ORDER BY {country}) list FROM invoices",
    "SELECT json_objectagg({state_name} : {notes} NULL ON NULL WITHOUT UNIQUE KEYS) FROM invoices",
    "SELECT json_arrayagg({notes} ORDER BY {row_no} DESC ABSENT ON NULL RETURNING jsonb) all_notes FROM invoices",
    "SELECT {notes} IS JSON, {notes} IS NOT JSON OBJECT WITH UNIQUE KEYS wrong, {notes} IS JSON SCALAR FROM invoices",
    "SELECT {payload} -> {notes}, {payload} ->> 'client' buyer, {payload} #>> ARRAY[{state_name}] FROM invoices",
    "SELECT {payload} @> {payload}, {payload} <@ {payload}, {payload} ? {notes} found FROM invoices",
    "SELECT {payload} ?| {tag_list}, {payload} - {notes} rest FROM invoices WHERE {payload} @? '$.a'",
    # Arrays and operators
    "SELECT {tag_list}[{row_no}] tag, {tag_list}[1:{row_no}], {tag_list}[{row_no}:], {tag_list}[:{row_no}]"
    " FROM invoices",
    "SELECT ARRAY[[{row_no}, 1], [2, {invoice_id}]] grid, ARRAY(SELECT {email} FROM clients) mails FROM invoices",
    "SELECT {notes} = ANY ({tag_list}), {notes} <> ALL ({tag_list}) FROM invoices WHERE {notes} = SOME ({tag_list})",
    "SELECT {tag_list} <@ {tag_list}, {tag_list} && {tag_list}, {tag_list} || {notes} more FROM invoices",
    "SELECT {net_total} OPERATOR(pg_catalog.+) {tax_total} gross, OPERATOR(pg_catalog.-) {net_total} FROM invoices",
    "SELECT to_tsvector({notes}) @@ to_tsquery({state_name}) hit, {notes} ^@ {state_name} starts FROM invoices",
    "SELECT {row_no} & 5, {row_no} | {client_id} joined, ~ {row_no} inverse, {row_no} ^ 2 squared FROM invoices",
    "SELECT @ {net_total}, |/ {tax_total} root, - {row_no} below FROM invoices WHERE {notes} ~* {state_name}",
    "SELECT ({issued_on}, {due_date}) OVERLAPS ({issued_on}, {due_date}) busy FROM invoices",
    "SELECT client_id FROM invoices WHERE ({issued_on}, {due_date}) OVERLAPS (DATE '2025-01-01', {due_date})",
    "SELECT {net_total} BETWEEN SYMMETRIC {tax_total} AND {row_no} inside FROM invoices",
    "SELECT 1 FROM invoices WHERE {net_total} NOT BETWEEN ASYMMETRIC {tax_total} AND {row_no}",
    "SELECT {net_total} IS DISTINCT FROM {tax_total}, {notes} IS NOT DISTINCT FROM {state_name} same FROM invoices",
    "SELECT {notes} ISNULL, {notes} NOTNULL filled, {is_paid} IS NOT UNKNOWN sure, {is_paid} IS TRUE FROM invoices",
    "SELECT 1 FROM clients WHERE {email} LIKE {full_name} ESCAPE {country} AND {email} NOT ILIKE {country}",
    "SELECT 1 FROM clients WHERE {email} NOT SIMILAR TO {full_name} ESCAPE '!' OR {email} LIKE ANY (ARRAY[{country}])",
    "SELECT ROW({email}, {country}) pair FROM clients WHERE ({email}, {country}) IN (({full_name}, 'x'))",
    "SELECT CASE {email} WHEN {country} THEN {full_name} ELSE {time_zone} END label FROM clients",
    "SELECT NOT {is_paid} open, 1 FROM invoices WHERE NOT {is_paid} OR EXISTS (SELECT {email} FROM clients)",
    # Aggregates and windows
    "SELECT COUNT(*) FILTER (WHERE {is_paid}) settled, SUM({net_total}) FILTER (WHERE {tax_total} > 5) FROM invoices",
    "SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {net_total}) middle, MAX({tax_total}) top FROM invoices",
    "SELECT mode() WITHIN GROUP (ORDER BY {state_name} DESC NULLS LAST), MIN({notes}) lowest FROM invoices",
    "SELECT STRING_AGG(DISTINCT {notes}, ',' ORDER BY {notes}) list, COUNT(DISTINCT {state_name}) FROM invoices",
    "SELECT ARRAY_AGG(ALL {notes} ORDER BY {row_no} DESC NULLS LAST, {issued_on}) FROM invoices",
    "SELECT SUM({net_total}) OVER (PARTITION BY {state_name} ORDER BY {issued_on} ROWS BETWEEN 3 PRECEDING"
    " AND CURRENT ROW) running, {notes} FROM invoices",
    "SELECT AVG({net_total}) OVER (ORDER BY {issued_on} DESC RANGE BETWEEN INTERVAL '7 days' PRECEDING"
    " AND UNBOUNDED FOLLOWING EXCLUDE CURRENT ROW) FROM invoices",
    "SELECT COUNT(*) OVER (ORDER BY {net_total}::numeric(8,2) ROWS 2 PRECEDING) busy, {notes} FROM invoices",
    "SELECT COUNT(*) OVER (ORDER BY {state_name} NULLS FIRST GROUPS 2 PRECEDING EXCLUDE TIES) FROM invoices",
    "SELECT COUNT(*) OVER (ROWS UNBOUNDED PRECEDING EXCLUDE NO OTHERS) place, {notes} FROM invoices",
    "SELECT RANK() OVER recent, LAG({notes}, 1) OVER (recent ROWS CURRENT ROW) earlier FROM invoices"
    " WINDOW recent AS (PARTITION BY {client_id} ORDER BY {issued_on})",
    # Clauses
    "SELECT DISTINCT {email} address, {country} FROM clients",
    "SELECT DISTINCT UPPER({email}) loud, {country} FROM clients",
    "SELECT ALL {email} FROM clients",
    "SELECT DISTINCT ON ({country}, {level_no}) {email} address FROM clients ORDER BY {country}, {level_no}",
    "SELECT GROUPING({country}, {level_no}) FROM clients GROUP BY GROUPING SETS (({country}, {level_no}), ())",
    "SELECT 1 FROM clients GROUP BY DISTINCT ROLLUP ({country}, {level_no}), CUBE ({email}), {time_zone}",
    "SELECT COUNT(*) total FROM clients GROUP BY {country} HAVING MAX({level_no}) > 5 ORDER BY total, MIN({email})",
    "SELECT client_id FROM clients ORDER BY {email} USING <, {country} DESC NULLS LAST, {level_no} NULLS FIRST",
    "SELECT client_id FROM clients ORDER BY {email} USING OPERATOR(pg_catalog.>) FETCH FIRST ROW ONLY",
    "SELECT client_id FROM clients ORDER BY {email} OFFSET 5 ROWS FETCH NEXT 5 ROWS WITH TIES",
    "SELECT client_id FROM clients c WHERE {email} = 'x' FOR NO KEY UPDATE OF c SKIP LOCKED",
    "SELECT client_id FROM clients c WHERE {email} = 'x' LIMIT ALL FOR SHARE NOWAIT",
    "SELECT {country} FROM clients buyers, invoices bills WHERE {notes} = {email} FOR UPDATE OF buyers, bills NOWAIT",
    # Names that look like something else
    'SELECT {email} AS "from", {country} "order by", {level_no} ")" FROM clients ORDER BY "order by", ")"',
    'SELECT land FROM (SELECT {email} AS ")", {country} land FROM clients) t WHERE ")" = \'x\'',
    "SELECT {notes} IS NOT NULL object, {row_no} IS NULL scalar FROM invoices ORDER BY object, scalar",
    "SELECT COUNT(*), UPPER({country}) FROM clients c GROUP BY {country} ORDER BY upper DESC",
    "SELECT t.upper, t.sum FROM (SELECT UPPER({country}), SUM({level_no}) FROM clients GROUP BY {country}) t",
    "SELECT (SELECT MAX({level_no}) FROM clients) best",
    "SELECT CASE WHEN {level_no} > 5 THEN 'high' END level, COUNT(*) FROM clients GROUP BY level ORDER BY level",
    "SELECT U&'d!0061ta' UESCAPE '!' label, LENGTH({email}) length FROM clients ORDER BY length, label",
    # FROM
    "SELECT word, position, {email} FROM clients, LATERAL (SELECT {country} AS word, {level_no} position) extra",
    "SELECT part, {notes} FROM invoices CROSS JOIN LATERAL unnest({tag_list}) WITH ORDINALITY AS u(part, position)",
    "SELECT part, place FROM invoices, unnest({tag_list}) WITH ORDINALITY u(part, place) WHERE {notes} = part",
    "SELECT v.code, v.size FROM clients, LATERAL (VALUES (1, {email}), ({level_no}, {country})) v(size, code)",
    "SELECT a.number, a.mail, a.{country} FROM clients AS a (number, person, mail)",
    "SELECT mail, {time_zone} FROM clients a (number, person, mail) WHERE a.person = 'x'",
    "SELECT c.address, c.land FROM (SELECT {email}, {country} FROM clients) c (address, land)",
    "SELECT v.code FROM (VALUES (1, 'x'), (2, 'y')) AS v(size, code) JOIN clients ON v.code = {country}",
    "SELECT r.state, r.taxes FROM invoices, jsonb_to_record({payload}) AS r(state varchar(9), taxes double precision)",
    "SELECT state, clock FROM invoices, jsonb_to_record({payload}) AS (state text, clock time without time zone)",
    "SELECT tag, step, {notes} FROM invoices, unnest({tag_list}) tag CROSS JOIN generate_series(1, 5) AS step",
    "SELECT t.{email}, u.{country} FROM (SELECT {email} FROM clients) t, (SELECT {country} FROM clients) AS u",
    "SELECT * FROM invoices, ROWS FROM (unnest({tag_list}), generate_series(1, {row_no})) AS both_lists(tag, step)",
    "SELECT {email} FROM ONLY clients TABLESAMPLE bernoulli (50) REPEATABLE (7) WHERE {country} = 'x'",
    "SELECT {email} FROM clients buyers TABLESAMPLE SYSTEM (50), invoices WHERE {notes} = {email}",
    "SELECT {email}, {notes} FROM clients JOIN invoices USING ({client_id}) AS shared WHERE {country} = 'x'",
    "SELECT {email} FROM clients c JOIN invoices i ON {notes} = ANY (ARRAY[{email}, {state_name}]) AND {is_paid}",
    "SELECT c.{email} FROM clients c FULL JOIN invoices i ON {notes} = {email} FULL OUTER JOIN clients d ON TRUE",
    "SELECT {email} FROM clients c NATURAL JOIN invoices i WHERE {notes} ISNULL OR {row_no} NOTNULL",
    "SELECT {email} FROM clients WHERE {country} = 'x' INTERSECT SELECT {notes} FROM invoices WHERE {is_paid}"
    " EXCEPT SELECT {full_name} FROM clients",
    "SELECT {email} FROM clients NATURAL LEFT OUTER JOIN invoices FULL JOIN (SELECT 1 AS one) o ON {row_no} = one",
    # WITH
    "WITH recent AS MATERIALIZED (SELECT {email} FROM clients) SELECT recent.{email} address FROM recent",
    "WITH recent(address, land) AS NOT MATERIALIZED (SELECT {email}, {country} FROM clients)"
    " SELECT land FROM recent, invoices WHERE {notes} = address",
    "WITH RECURSIVE tree(id, parent) AS (SELECT {client_id}, {level_no} FROM clients UNION ALL"
    " SELECT client_id, {level_no} FROM clients, tree WHERE {client_id} = parent)"
    " SEARCH DEPTH FIRST BY id, parent SET position SELECT id, position FROM tree ORDER BY position",
    "WITH RECURSIVE tree(id, parent) AS (SELECT {client_id}, {level_no} FROM clients UNION ALL"
    " SELECT client_id, {level_no} FROM clients, tree WHERE {client_id} = parent)"
    " CYCLE id SET repeated TO 'Y' DEFAULT 'N' USING route SELECT id, repeated, route FROM tree",
    *NESTED,
    # Words that are values
    "SELECT CURRENT_DATE - {issued_on} days, CURRENT_TIMESTAMP(3) - {paid_at}, LOCALTIMESTAMP moment FROM invoices",
    "SELECT current_time clock, localtime, current_timestamp moment, current_user, system_user, {notes} FROM invoices",
    "SELECT bool 'on', box '((0,0),(1,1))', bytea 'a', cidr '10.0.0.0/8', circle '<(0,0),1>', json '1', jsonb '1',"
    " jsonpath '$.a', line '{1,1,1}', lseg '((0,0),(1,1))', macaddr '08:00:2b:01:02:03', money '5', {notes}"
    " FROM invoices",
    "SELECT path '((0,0),(1,1))', point '(0,0)', polygon '((0,0),(1,1))', real '1.5', regclass 'pg_class', text 'a',"
    " timestamptz '2025-01-01', timetz '10:00', tsquery 'a', tsvector 'a', xml '<a/>',"
    " uuid '00000000-0000-0000-0000-000000000000', {notes} FROM invoices",
    "SELECT user, session_user me, current_user, current_role, current_schema, current_catalog, {notes} FROM invoices",
    "SELECT ctid, tableoid origin, xmin, xmax, cmin, cmax, {notes} FROM invoices WHERE {notes} IS NOT NULL",
]

MYSQL = [
    # Words right after SELECT
    "SELECT DISTINCTROW {email} FROM clients",
    "SELECT HIGH_PRIORITY {email} address FROM clients",
    "SELECT STRAIGHT_JOIN {email}, {notes} FROM clients, invoices",
    "SELECT STRAIGHT_JOIN 5 five, {email} FROM clients",
    "SELECT SQL_NO_CACHE DISTINCT {email} FROM clients",
    "SELECT SQL_CACHE {email} FROM clients",
    "SELECT ALL HIGH_PRIORITY SQL_SMALL_RESULT SQL_BIG_RESULT SQL_BUFFER_RESULT {email} FROM clients",
    "SELECT SQL_CALC_FOUND_ROWS {email}, {country} FROM clients",
    # Functions with words between their arguments
    "SELECT SUBSTRING({email} FROM {client_id} FOR {level_no}) part, SUBSTR({email} FROM 3) FROM clients",
    "SELECT TRIM({email}), TRIM({country} FROM {email}), TRIM(BOTH {country} FROM {email}) short FROM clients",
    "SELECT TRIM(LEADING 'x' FROM {email}), TRIM(TRAILING FROM {email}), POSITION({country} IN {email}) FROM clients",
    "SELECT EXTRACT(YEAR_MONTH FROM {issued_on}), EXTRACT(MICROSECOND FROM {paid_at}) part FROM invoices",
    "SELECT TIMESTAMPDIFF(MICROSECOND, {issued_on}, {due_date}), TIMESTAMPADD(WEEK, {row_no}, {issued_on})"
    " FROM invoices",
    "SELECT DATE_FORMAT({issued_on}, GET_FORMAT(TIME, 'EUR')), DATEDIFF({due_date}, {issued_on}) days FROM invoices",
    "SELECT CONVERT({email} USING utf8mb4), CHAR({level_no}, 77 USING utf8mb4) letter FROM clients",
    "SELECT CONVERT({row_no}, CHAR(5)), CONVERT({notes}, TIME), CONVERT({tax_total}, UNSIGNED INTEGER) whole"
    " FROM invoices",
    "SELECT CAST({notes} AS CHAR(5) CHARACTER SET latin1), CAST({net_total} AS SIGNED INTEGER) whole FROM invoices",
    "SELECT CAST({notes} AS CHAR CHARSET utf8mb4), CAST({paid_at} AS TIME(3)) clock, CAST({notes} AS BINARY(5))"
    " FROM invoices",
    "SELECT GROUP_CONCAT(DISTINCT {email} ORDER BY {country} DESC, {level_no} SEPARATOR ' - ') list FROM clients",
    "SELECT GROUP_CONCAT({email} ORDER BY {country} SEPARATOR ',' LIMIT 2) list, MAX({level_no}) FROM clients",
    "SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {net_total}) OVER (PARTITION BY {client_id}) middle, {notes}"
    " FROM invoices",
    "SELECT CAST({paid_at} AT TIME ZONE '+00:00' AS DATETIME(2)) moment, {notes} FROM invoices",
    "SELECT GROUP_CONCAT({email} SEPARATOR ' '), MAX({country}) highest FROM clients",
    "SELECT MATCH ({email}) AGAINST ('x'), MATCH ({email}) AGAINST ('x' IN BOOLEAN MODE) score FROM clients",
    "SELECT 1 FROM clients WHERE MATCH ({email}) AGAINST ('x' IN NATURAL LANGUAGE MODE WITH QUERY EXPANSION)"
    " AND {country} = 'x'",
    "SELECT MATCH ({email}) AGAINST ('x' WITH QUERY EXPANSION) score, {country} FROM clients",
    "SELECT WEIGHT_STRING({email}), HEX(WEIGHT_STRING({email} AS CHAR(5))) weight, {country} FROM clients",
    "SELECT IF({is_paid}, {notes}, {state_name}) label, IFNULL({notes}, {state_name}), INSERT({notes}, 1, 2, 'x')"
    " FROM invoices",
    # INTERVAL
    "SELECT {issued_on} + INTERVAL {row_no} DAY, {issued_on} - INTERVAL ({row_no} + 1) MONTH earlier FROM invoices",
    "SELECT 1 FROM invoices WHERE {due_date} > {issued_on} + INTERVAL {row_no} SQL_TSI_DAY AND {row_no} = 5",
    "SELECT {notes} FROM invoices WHERE {paid_at} > NOW() + INTERVAL '1' DAY_MICROSECOND + INTERVAL '1' DAY_MINUTE"
    " + INTERVAL '1' DAY_SECOND + INTERVAL '1' HOUR_MICROSECOND + INTERVAL '1' HOUR_MINUTE + INTERVAL '1' HOUR_SECOND"
    " + INTERVAL '1' MINUTE_MICROSECOND + INTERVAL '1' SECOND_MICROSECOND + INTERVAL '1' YEAR_MONTH AND {row_no} = 5",
    "SELECT {notes} FROM invoices WHERE {paid_at} > NOW() + INTERVAL 1 SQL_TSI_SECOND + INTERVAL 1 SQL_TSI_MINUTE"
    " + INTERVAL 1 SQL_TSI_HOUR + INTERVAL 1 SQL_TSI_WEEK + INTERVAL 1 SQL_TSI_MONTH + INTERVAL 1 SQL_TSI_QUARTER"
    " + INTERVAL 1 SQL_TSI_YEAR AND {row_no} = 5",
    "SELECT DATE_ADD({issued_on}, INTERVAL IF({is_paid}, 1, {row_no}) DAY) later, {notes} FROM invoices",
    "SELECT DATE_ADD({paid_at}, INTERVAL {row_no} DAY_HOUR), {paid_at} + INTERVAL '1:2' MINUTE_SECOND later"
    " FROM invoices",
    "SELECT INTERVAL {row_no} MICROSECOND + {paid_at} later, INTERVAL({row_no}, 1, {invoice_id}) slot FROM invoices",
    # Operators
    "SELECT {net_total} DIV {tax_total} whole, {net_total} MOD {tax_total}, {row_no} DIV -5 less FROM invoices",
    "SELECT -{row_no} DIV {client_id} less, {row_no} MOD -{client_id}, {is_paid} XOR -{row_no} odd FROM invoices",
    "SELECT {row_no} RLIKE -{client_id}, {row_no} REGEXP -{client_id} alike FROM invoices",
    "SELECT {row_no} BETWEEN {tax_total} DIV 2 AND {net_total} inside FROM invoices",
    "SELECT {is_paid} XOR {row_no} odd, NOT {is_paid}, ! {is_paid} open, {is_paid} IS NOT UNKNOWN sure FROM invoices",
    "SELECT {email} RLIKE {country}, {email} NOT REGEXP {country} other, {email} SOUNDS LIKE {full_name} FROM clients",
    "SELECT BINARY {email}, {email} = BINARY {country} same, {email} <=> {full_name} FROM clients",
    "SELECT {email} COLLATE utf8mb4_bin address, {country} LIKE {email} ESCAPE '!' FROM clients",
    "SELECT 1 FROM clients WHERE {email} LIKE {country} AND NOT {level_no} AND ({email} || {country} && {level_no})",
    "SELECT {net_total} BETWEEN {tax_total} AND {row_no} inside, ({notes}, {row_no}) = ({state_name}, 5) FROM invoices",
    "SELECT @total := {net_total} running, @@session.sql_mode, @total + {tax_total} FROM invoices",
    "SELECT {payload}->'$.client', {payload}->>'$.state' state FROM invoices",
    "SELECT 5 MEMBER OF ({payload}), {notes} MEMBER OF ({payload}) known FROM invoices",
    # Values
    "SELECT _armscii8'abcd', _ascii'abcd', _big5'abcd', _binary'abcd', _cp1250'abcd', _cp1251'abcd', _cp1256'abcd',"
    " _cp1257'abcd', _cp850'abcd', _cp852'abcd', _cp866'abcd', _cp932'abcd', _dec8'abcd', _eucjpms'abcd',"
    " _euckr'abcd', _gb18030'abcd', _gb2312'abcd', _gbk'abcd', _geostd8'abcd', _greek'abcd', _hebrew'abcd',"
    " {email} FROM clients",
    "SELECT _hp8'abcd', _keybcs2'abcd', _koi8r'abcd', _koi8u'abcd', _latin2'abcd', _latin5'abcd', _latin7'abcd',"
    " _macce'abcd', _macroman'abcd', _sjis'abcd', _swe7'abcd', _tis620'abcd', _ucs2'abcd', _ujis'abcd',"
    " _utf16'abcd', _utf16le'abcd', _utf32'\\0\\0\\0a', _utf8'abcd', _utf8mb3'abcd', {email} FROM clients",
    "SELECT _utf8mb4'text' COLLATE utf8mb4_bin intro, _latin1 X'4D' letter, {email} FROM clients",
    "SELECT DATE({paid_at}) 'Day', TIME({paid_at}) \"Clock 24\", TIMESTAMP({issued_on}) AS 'Moment', {notes}"
    " FROM invoices",
    "SELECT N'text', 0x4D, b'01', DATE '2025-01-01' first_day, TIME '10:00' clock, {email} FROM clients",
    "SELECT CURRENT_DATE - {issued_on} days, UTC_DATE, UTC_TIME, UTC_TIMESTAMP moment, CURRENT_USER FROM invoices",
    "SELECT { d '2025-01-01' } first_day, { fn UPPER({notes}) } loud FROM invoices",
    # JSON
    "SELECT JSON_OBJECT('state', {notes}, {state_name}, {row_no}) packed, JSON_ARRAY({notes}, 5) FROM invoices",
    "SELECT JSON_VALUE({payload}, '$.a' RETURNING DECIMAL(4, 2) DEFAULT 5 ON EMPTY ERROR ON ERROR) price, {notes}"
    " FROM invoices",
    "SELECT place, jt.label, price, moment, {notes} FROM invoices, JSON_TABLE({payload}, '$[*]' COLUMNS ("
    "place FOR ORDINALITY, label VARCHAR(9) PATH '$.a' DEFAULT '\"x\"' ON EMPTY ERROR ON ERROR, present INT EXISTS PATH"
    " '$.b', NESTED PATH '$.c[*]' COLUMNS (price DECIMAL(9, 2) PATH '$', moment TIME PATH '$.t'))) AS jt",
    # Windows
    "SELECT RANK() OVER (ORDER BY {net_total} DIV {tax_total}) place, {notes} FROM invoices",
    "SELECT LAG({net_total}) OVER (PARTITION BY {state_name} ORDER BY {issued_on}) earlier, {notes} FROM invoices",
    "SELECT LAG({net_total}, 2) RESPECT NULLS OVER (ORDER BY {issued_on}) earlier, {notes} FROM invoices",
    "SELECT NTH_VALUE({net_total}, 2) FROM FIRST RESPECT NULLS OVER (ORDER BY {issued_on}), {notes}, {state_name}"
    " FROM invoices",
    "SELECT SUM({net_total}) OVER (ORDER BY {issued_on} RANGE BETWEEN INTERVAL 7 DAY PRECEDING AND CURRENT ROW),"
    " {notes} FROM invoices",
    "SELECT COUNT(*) OVER (ORDER BY {issued_on} + INTERVAL 1 WEEK ROWS 2 PRECEDING) busy, {notes} FROM invoices",
    "SELECT ROW_NUMBER() OVER recent, AVG({net_total}) OVER (recent ROWS UNBOUNDED PRECEDING) FROM invoices"
    " WINDOW recent AS (PARTITION BY {client_id} ORDER BY {issued_on})",
    # Clauses
    "SELECT COUNT(*) total FROM clients GROUP BY {country}, {level_no} WITH ROLLUP HAVING MAX({email}) > 'x'",
    "SELECT GROUPING({country}) FROM clients GROUP BY {country} WITH ROLLUP ORDER BY GROUPING({country})",
    "SELECT {country} FROM clients WHERE {email} = 'x' ORDER BY {level_no} DESC LIMIT 5 OFFSET 2",
    "SELECT {country} FROM clients WHERE {email} = 'x' LOCK IN SHARE MODE",
    "SELECT {country} FROM clients LOCK IN SHARE MODE",
    "SELECT {country} FROM clients c WHERE {email} = 'x' FOR UPDATE",
    "SELECT {country} FROM clients c WHERE {email} = 'x' FOR SHARE OF c SKIP LOCKED",
    "SELECT {country} FROM clients ORDER BY {email} OFFSET 5 ROWS FETCH NEXT 5 ROWS ONLY",
    "SELECT {country} FROM clients ORDER BY {email} FETCH FIRST ROW WITH TIES",
    "SELECT {country} FROM clients WHERE {email} = 'x' LIMIT 5 ROWS EXAMINED 100",
    "SELECT {country} FROM clients WHERE {email} = 'x' LIMIT ROWS EXAMINED 100",
    "SELECT IF({level_no} > 5, 'high', 'low') level, COUNT(*) FROM clients GROUP BY level ORDER BY level",
    "SELECT DATE({paid_at}) date, TIME({paid_at}) time, YEAR({issued_on}) year FROM invoices ORDER BY date, time",
    # FROM
    "SELECT 1 FROM clients STRAIGHT_JOIN invoices ON {notes} = {email} WHERE {country} = 'x'",
    "SELECT 1 FROM clients c JOIN invoices ON {notes} SOUNDS LIKE {email} OR {notes} REGEXP SUBSTRING({country}, 2)",
    "SELECT 1 FROM clients c JOIN invoices ON ({is_paid}) XOR {row_no}",
    "SELECT {email} FROM clients IGNORE INDEX (idx_country) WHERE {country} = 'x'",
    "SELECT {email} FROM (clients c JOIN invoices i ON {notes} = {email})",
    "SELECT {email} FROM clients c NATURAL JOIN invoices i WHERE {country} = {notes} INTERSECT SELECT {notes}"
    " FROM invoices",
    "SELECT t.{email}, {notes} FROM (SELECT {email} FROM clients FOR UPDATE) t, invoices",
    "SELECT t.{email}, u.{country} FROM (SELECT {email} FROM clients) t, (SELECT {country} FROM clients) AS u",
    "SELECT {email} FROM clients c USE INDEX (idx_country) IGNORE INDEX FOR ORDER BY (idx_email) WHERE {country} = 'x'",
    "SELECT {email} FROM clients FORCE KEY FOR JOIN (idx_country, idx_email), invoices i WHERE {notes} = {email}",
    "SELECT {email} FROM clients FORCE INDEX (PRIMARY) JOIN invoices i USE INDEX () ON {notes} = {email}",
    "SELECT v.code, {email} FROM (VALUES ROW(1, 'x'), ROW(2, 'y')) AS v(size, code), clients",
    "SELECT {email} FROM clients c LEFT JOIN (invoices i CROSS JOIN (SELECT 1 one) o) USING ({client_id})"
    " WHERE {notes} = {email}",
    "(SELECT {email} FROM clients ORDER BY {country} LIMIT 5) UNION ALL (SELECT {notes} FROM invoices)",
    "SELECT word, {email} FROM clients, LATERAL (SELECT {country} AS word) extra",
    "SELECT word, {email} FROM clients CROSS JOIN (SELECT 'x' word UNION SELECT {notes} FROM invoices) words",
    "WITH RECURSIVE tree(id, parent) AS (SELECT {client_id}, {level_no} FROM clients UNION ALL"
    " SELECT id + 1, parent FROM tree WHERE id < 5) SELECT id, parent FROM tree",
    "SELECT {email} FROM clients EXCEPT SELECT {notes} FROM invoices ORDER BY 1",
    *NESTED,
    # Values, names and comments as MySQL writes them
    'SELECT {email} FROM clients JOIN invoices ON {notes} = "email of clients" AND {net_total}<@amount',
    "SELECT {email} AS `from`, {country} `order by`, {level_no} `)` FROM clients ORDER BY `order by`, `)`",
    "SELECT (SELECT MAX({level_no}) FROM clients) best",
    "SELECT {email} \"Client Email\", COUNT(*) 'Total Clients' FROM clients GROUP BY {email} # by country",
    'SELECT {email} FROM clients WHERE {country} = "country" AND {full_name} LIKE "%email%" -- the names',
]

# Taken from the documentation of a later version: PostgreSQL 16 has no AT LOCAL
POSTGRES_17 = ["SELECT {last_login} AT LOCAL local_time, {email} FROM clients"]

FORMS = [(DatabaseType.POSTGRES, form) for form in (*POSTGRES, *POSTGRES_17)] + [
    (DatabaseType.MYSQL, form) for form in MYSQL
]
_COLUMN = re.compile(r"\{(\w+)\}")


def table(name: str, columns: list[str]) -> TableInfo:
    listed = [{"name": column} for column in columns]
    return TableInfo(name=name, schema="shop", columns=listed, primary_keys=[], foreign_keys=[], indexes=[])


def tables(extra: list[str] | None = None) -> list[TableInfo]:
    return [table(name, [*columns, *(extra or [])]) for name, columns in COLUMNS.items()]


def misspellings(form: str) -> list[tuple[str, str]]:
    """The form with one column misspelt at a time, and the misspelt name."""
    correct = _COLUMN.sub(r"\1", form)
    texts = []
    for place in _COLUMN.finditer(form):
        start = len(_COLUMN.sub(r"\1", form[: place.start()]))
        name = place[1]
        texts.append((correct[:start] + name + "s" + correct[start + len(name) :], name + "s"))
    return texts


@pytest.mark.asyncio
@pytest.mark.parametrize(("database_type", "form"), FORMS, ids=lambda value: str(getattr(value, "value", value))[:70])
async def test_no_word_of_a_correct_form_is_a_missing_column(database_type: DatabaseType, form: str) -> None:
    sql = _COLUMN.sub(r"\1", form)
    # Every word that is not a column has a column with a close name, so taking one for a column shows
    names = {column for columns in COLUMNS.values() for column in columns}
    words = {word.lower() for word in re.findall(r"[A-Za-z_]\w+", re.sub(r"'[^']*'", "", sql))} - names
    near = [f"{word}_x" for word in sorted(words)]

    assert await RegexQueryValidator(database_type).validate_columns(sql, tables(near)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("database_type", "sql", "missing"),
    [(database_type, *text) for database_type, form in FORMS for text in misspellings(form)],
    ids=lambda value: str(getattr(value, "value", value))[:70],
)
async def test_a_misspelt_column_is_found_in_every_place(database_type: DatabaseType, sql: str, missing: str) -> None:
    errors = await RegexQueryValidator(database_type).validate_columns(sql, tables())

    assert [re.findall("'(.+?)'", error)[0] for error in errors] == [missing]


# Words that mean something to the reader in one place, and that the servers take for a column anywhere else
WORDS = [
    *(
        "_binary",
        "absent",
        "breadth",
        "columns",
        "content",
        "cube",
        "cycle",
        "depth",
        "div",
        "document",
        "encoding",
        "error",
    ),
    *("escape", "exclude", "filter", "first", "following", "force", "format", "groups", "ignore", "json"),
    *("keys", "last", "local", "lock", "materialized", "member", "minus", "mod", "name", "nested", "nulls"),
    *(
        "operator",
        "ordinality",
        "passing",
        "path",
        "preceding",
        "preserve",
        "qualify",
        "range",
        "recursive",
        "respect",
        "rollup",
    ),
    *("row", "rows", "scalar", "search", "sets", "sounds", "standalone", "straight_join", "strip", "ties", "top"),
    *("type", "unbounded", "use", "utc_date", "utf8", "value", "version", "within", "without", "xor", "zone"),
]
PLACES = [
    "SELECT {word} FROM items",
    "SELECT {word}, item_id FROM items",
    "SELECT {word} tagged FROM items",
    'SELECT {word} "Tagged 5" FROM items',
    "SELECT {word} + 5 FROM items",
    "SELECT MAX({word}) tagged FROM items",
    "SELECT COUNT(DISTINCT {word}) FROM items",
    "SELECT item_id FROM items GROUP BY item_id, {word}",
    "SELECT item_id FROM items ORDER BY {word}",
    "SELECT item_id FROM items i JOIN (SELECT 1 one) o ON {word} = 1",
    "SELECT item_id FROM items WHERE {word} > 5 AND item_id = {word} ORDER BY {word} DESC",
    "SELECT i.{word} + 5 tagged FROM items i",
    "SELECT CASE WHEN {word} IS NULL THEN 5 ELSE {word} END FROM items",
]
POSTGRES_PLACES = [
    "SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY {word}) FROM items",
    "SELECT RANK() OVER (PARTITION BY item_id, {word}) FROM items",
    "SELECT item_id IS DISTINCT FROM {word} FROM items",
    "SELECT {word} FROM items, json_to_record('[]') AS r(n text, m json)",
]
MYSQL_PLACES = [
    "SELECT GROUP_CONCAT({word} SEPARATOR '-') FROM items",
    "SELECT {word} FROM items, JSON_TABLE('[]', '$[*]' COLUMNS (n TEXT PATH '$.a', NESTED PATH '$.b' COLUMNS"
    " (m INT PATH '$'))) j",
]
MYSQL_WORDS = [
    *(
        "array",
        "asymmetric",
        "ctid",
        "nested",
        "only",
        "operator",
        "path",
        "text",
        "user",
        "value",
        "variadic",
        "version",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("database_type", "word"),
    [(DatabaseType.POSTGRES, word) for word in WORDS] + [(DatabaseType.MYSQL, word) for word in MYSQL_WORDS],
    ids=lambda value: str(getattr(value, "value", value)),
)
async def test_a_word_of_the_language_can_be_a_misspelt_column(database_type: DatabaseType, word: str) -> None:
    validator = RegexQueryValidator(database_type)
    places = [*PLACES, *(POSTGRES_PLACES if database_type == DatabaseType.POSTGRES else MYSQL_PLACES)]
    for sql in (place.format(word=word) for place in places):
        assert len(await validator.validate_columns(sql, [table("items", ["item_id", f"the_{word}"])])) == 1, sql
        assert await validator.validate_columns(sql, [table("items", ["item_id", word])]) == [], sql


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("database_type", "sql"),
    [
        # A modifier of MariaDB, which MySQL 8.4 does not have
        (DatabaseType.MYSQL, "SELECT sql_cache FROM items"),
        (DatabaseType.MYSQL, "SELECT sql_cache + 5 FROM items"),
        (DatabaseType.MYSQL, "SELECT NOW() + INTERVAL sql_cache DAY FROM items"),
        # In quotes a reserved word is only a name
        (DatabaseType.MYSQL, "SELECT `leading` FROM items"),
        (DatabaseType.MYSQL, "SELECT item_id, `for` FROM items WHERE `for` = 5"),
        (DatabaseType.POSTGRES, 'SELECT "leading" FROM items'),
        (DatabaseType.POSTGRES, 'SELECT item_id, "for" FROM items WHERE "for" = 5'),
    ],
)
async def test_a_misspelt_column_can_have_the_name_of_a_word(database_type: DatabaseType, sql: str) -> None:
    items = [table("items", ["item_id", "the_sql_cache", "the_leading", "the_for"])]

    assert len(await RegexQueryValidator(database_type).validate_columns(sql, items)) == 1


@pytest.mark.asyncio
async def test_interval_can_be_a_column_in_postgresql_and_only_a_table_in_mysql() -> None:
    items = [table("items", ["interval", "tagged_on"])]
    only = [table("only", ["the_total"])]

    assert (
        await RegexQueryValidator(DatabaseType.POSTGRES).validate_columns("SELECT interval tagged FROM items", items)
        == []
    )
    assert len(await RegexQueryValidator(DatabaseType.MYSQL).validate_columns("SELECT total FROM only", only)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("database_type", "form"), FORMS, ids=lambda value: str(getattr(value, "value", value))[:70])
async def test_a_query_cut_anywhere_can_be_read(database_type: DatabaseType, form: str) -> None:
    # A model can stop in the middle of its answer
    sql = _COLUMN.sub(r"\1", form)
    for cut in re.finditer(r"\b", sql):
        await RegexQueryValidator(database_type).validate_columns(sql[: cut.start()], tables())
        await RegexQueryValidator(database_type).validate_columns(sql[cut.start() :], tables())


@pytest.mark.asyncio
@pytest.mark.parametrize("database_type", [DatabaseType.POSTGRES, DatabaseType.MYSQL])
async def test_the_tables_of_a_cte_inside_from_are_read(database_type: DatabaseType) -> None:
    # buyer_id is a column of orders only, with a close one in users
    known = [table("orders", ["order_id", "buyer_id", "total"]), table("users", ["user_id", "buyer_ids", "city"])]
    sql = (
        "SELECT u.city, SUM(t.spent) FROM (WITH paid AS (SELECT buyer_id, total AS spent FROM orders)"
        " SELECT buyer_id, spent FROM paid) t JOIN users u ON u.user_id = t.buyer_id GROUP BY u.city"
    )

    assert await RegexQueryValidator(database_type).validate_columns(sql, known) == []
