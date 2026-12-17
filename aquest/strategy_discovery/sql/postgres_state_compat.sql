CREATE OR REPLACE FUNCTION aquest_json_value(value text, path text[]) RETURNS jsonb
LANGUAGE sql IMMUTABLE
RETURN CASE WHEN pg_input_is_valid(value, 'jsonb') THEN value::jsonb #> path END;

CREATE OR REPLACE FUNCTION aquest_json_text(value text, path text[]) RETURNS text
LANGUAGE sql IMMUTABLE
RETURN CASE WHEN pg_input_is_valid(value, 'jsonb') THEN value::jsonb #>> path END;

CREATE OR REPLACE FUNCTION aquest_try_date(value text) RETURNS date
LANGUAGE sql STABLE
RETURN CASE WHEN pg_input_is_valid(value, 'date') THEN value::date END;

CREATE OR REPLACE FUNCTION aquest_try_double(value text) RETURNS double precision
LANGUAGE sql IMMUTABLE
RETURN CASE WHEN pg_input_is_valid(value, 'double precision') THEN value::double precision END;

CREATE OR REPLACE FUNCTION aquest_try_bigint(value text) RETURNS bigint
LANGUAGE sql IMMUTABLE
RETURN CASE WHEN pg_input_is_valid(value, 'bigint') THEN value::bigint END;

CREATE OR REPLACE FUNCTION aquest_try_integer(value text) RETURNS integer
LANGUAGE sql IMMUTABLE
RETURN CASE WHEN pg_input_is_valid(value, 'integer') THEN value::integer END;

CREATE OR REPLACE FUNCTION aquest_try_boolean(value text) RETURNS boolean
LANGUAGE sql IMMUTABLE
RETURN CASE WHEN pg_input_is_valid(value, 'boolean') THEN value::boolean END;
