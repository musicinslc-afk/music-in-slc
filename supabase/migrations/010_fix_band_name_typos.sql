-- Correct two band names misspelled by their source listings.
-- The scraper now fixes these on the way in (TITLE_FIXES in ingest/slclive/normalize.py),
-- but it never rewrites a title that is already stored, so fix the stored rows here.
update events
set title = replace(title, 'Marmalde Chill', 'Marmalade Chill'),
    artists = array(select replace(a, 'Marmalde Chill', 'Marmalade Chill') from unnest(artists) as a)
where title ilike '%Marmalde Chill%';

update events
set title = replace(title, 'Haxy Honey', 'Hazy Honey'),
    artists = array(select replace(a, 'Haxy Honey', 'Hazy Honey') from unnest(artists) as a)
where title ilike '%Haxy Honey%';
