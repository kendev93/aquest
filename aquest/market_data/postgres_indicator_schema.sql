CREATE TABLE public.indicator_cache (
    market text NOT NULL,
    code text NOT NULL,
    timeframe text NOT NULL,
    price_basis text NOT NULL,
    formula_id text NOT NULL,
    formula_version text NOT NULL,
    data_fingerprint text NOT NULL,
    bar_offset BIGINT NOT NULL,
    data_start DATE,
    data_end DATE,
    data_length BIGINT NOT NULL,
    values_blob bytea NOT NULL,
    signals_blob bytea NOT NULL,
    computed_at TIMESTAMP NOT NULL,
    PRIMARY KEY (
        market, code, timeframe, price_basis, formula_id,
        formula_version, data_fingerprint, bar_offset
    )
);

CREATE TABLE public.custom_indicator_cache (
    market text NOT NULL,
    code text NOT NULL,
    timeframe text NOT NULL,
    price_basis text NOT NULL,
    formula_hash text NOT NULL,
    parameter_hash text NOT NULL,
    engine_version text NOT NULL,
    parameter_json text NOT NULL,
    value_names_json text NOT NULL,
    signal_names_json text NOT NULL,
    data_fingerprint text NOT NULL,
    data_start DATE,
    data_end DATE,
    data_length BIGINT NOT NULL,
    minimum_bars BIGINT NOT NULL,
    recommended_bars BIGINT NOT NULL,
    values_blob bytea NOT NULL,
    signals_blob bytea NOT NULL,
    computed_at TIMESTAMP NOT NULL,
    PRIMARY KEY (
        market, code, timeframe, price_basis, formula_hash,
        parameter_hash, engine_version, data_fingerprint
    )
);
