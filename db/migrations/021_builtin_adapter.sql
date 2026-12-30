-- The built-in agent adapter is no longer LangChain-based: rename it in stored worker manifests.
UPDATE worker_definitions
SET body = jsonb_set(body, '{adapter}', '"builtin"')
WHERE body ->> 'adapter' = 'langchain';

-- The Claude API refuses temperature; stored manifests only carry the old 0.0 default.
UPDATE worker_definitions
SET body = body - 'temperature'
WHERE body ->> 'provider' = 'anthropic';
