# Fashion Analytics Scraper
[![CI](https://github.com/kleinnconrad/dataset.fashion/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/kleinnconrad/dataset.fashion/actions/workflows/ci.yml)

A fashion analytics pipeline that runs twice a week (Tuesdays and Fridays) in GitHub Actions. It reads the RSS feeds of personal style blogs, renders new posts with `crawl4ai`, describes the outfits in their photos with Claude (`claude-sonnet-5-6`) and stores one record per outfit in this repository. A weekly job finds new blogs and maintains the list of sources without manual curation.

The repository [kleinnconrad/dataset.monitoring](https://github.com/kleinnconrad/dataset.monitoring) monitors this dataset together with the other dataset repositories. Its [site](https://kleinnconrad.github.io/dataset.monitoring/), rebuilt once a week, shows whether each pipeline is healthy and up to date, lists the tables with their columns, and runs SQL queries in the browser on the records of the last 14 days; the tables of this dataset are in the schema `fashion`.

## Table of Contents
- [Dataset Overview](#dataset-overview)
- [Pipeline Architecture](#pipeline-architecture)
- [Sources and Post Selection](#sources-and-post-selection)
- [Source Lifecycle](#source-lifecycle)
- [Record Schema 2.0](#record-schema-20)
- [Vocabularies](#vocabularies)
- [Data and State Files](#data-and-state-files)
- [Workflows](#workflows)
- [Configuration](#configuration)
- [Running Locally](#running-locally)
- [Dependency Management](#dependency-management)
- [Continuous Integration](#continuous-integration)
- [Setup](#setup)

## Dataset Overview
<!-- DATASET_OVERVIEW_START -->
**Last updated:** 2027-01-01 08:20 UTC

- **Schema 2.x records:** 2,331 outfits from 658 posts of 63 sources, published 2026-09-11 to 2027-01-01
- **Images reused across posts:** 0
- **Legacy records (schema 1.x):** 1,457 records in 119 files (2026-06-14 to 2026-10-10); collected without deduplication and without publish dates, and not included in the tables below
- **Sources:** 56 active, 5 probation, 71 dormant, 11 broken, 58 rejected, 2 retired

**Active sources** (posts processed since admission; posts skipped as republished are not included in Posts)

| Source | Country | Posts | Posts with outfits | Skipped as republished | Last post |
|---|---|---|---|---|---|
| pumpsandpushups.com | US | 54 | 94.4% (51) | 2 | 2026-12-27 |
| russh.com | AU | 43 | 67.4% (29) | 3 | 2026-12-30 |
| fashionshouldbefun.com | US | 42 | 66.7% (28) | 0 | 2026-12-30 |
| shelbeeontheedge.com | US | 37 | 64.9% (24) | 0 | 2027-01-01 |
| loverlygrey.com | US | 36 | 100.0% (36) | 0 | 2026-12-22 |
| thefashiontag.com | GB | 36 | 47.2% (17) | 0 | 2026-12-16 |
| fashion-note.me | US | 33 | 100.0% (33) | 0 | 2027-01-01 |
| permanentstyle.com | GB | 33 | 97.0% (32) | 0 | 2026-12-30 |
| caphillstyle.com | US | 32 | 53.1% (17) | 13 | 2026-12-22 |
| awellstyledlife.com | US | 31 | 80.6% (25) | 3 | 2026-12-30 |
| thecurvyfashionista.com | US | 28 | 82.1% (23) | 7 | 2026-12-30 |
| style-splash.com | GB | 27 | 70.4% (19) | 0 | 2026-12-30 |
| unefemme.net | US | 26 | 84.6% (22) | 2 | 2026-12-30 |
| 9to5chic.com | US | 23 | 60.9% (14) | 0 | 2026-12-27 |
| mummabstylish.com | GB | 22 | 100.0% (22) | 0 | 2026-12-28 |
| retrocat.de | DE | 22 | 50.0% (11) | 0 | 2027-01-01 |
| thewelldressedlife.com | US | 22 | 54.5% (12) | 5 | 2026-12-16 |
| femmesdebordees.fr | FR | 18 | 83.3% (15) | 0 | 2026-12-30 |
| reneeruin.com | AU | 18 | 83.3% (15) | 0 | 2026-12-30 |
| midlifechic.com | GB | 16 | 62.5% (10) | 3 | 2026-12-29 |
| cindyhattersleydesign.com | US | 15 | 60.0% (9) | 2 | 2026-12-29 |
| nofearoffashion.com | NL | 15 | 100.0% (15) | 0 | 2026-12-26 |
| vintagevixon.blogspot.com | GB | 15 | 100.0% (15) | 0 | 2026-12-31 |
| 50isnotold.com | US | 14 | 57.1% (8) | 1 | 2027-01-01 |
| isthismutton.com | GB | 13 | 69.2% (9) | 0 | 2026-12-30 |
| merricksart.com | US | 11 | 45.5% (5) | 0 | 2026-12-14 |
| mrm-style.com | RS | 11 | 72.7% (8) | 0 | 2026-12-18 |
| paulinehaute.blogspot.com | FR | 11 | 81.8% (9) | 0 | 2026-12-09 |
| bluecollarredlipstick.com | US | 10 | 40.0% (4) | 0 | 2026-12-15 |
| helloim50ish.com | US | 10 | 100.0% (10) | 1 | 2026-12-31 |
| ... 26 more | | | | | |

**Fields (schema 2.1)**

| Field | Description | Known values | Distinct values |
|---|---|---|---|
| `framing` | Widest view of the person among the images of this outfit. | 100.0% (2,331) | 4 |
| `photo_context` | Who is shown: the blogger or another private person, models in a brand campaign or catalog image, or an editorial or street-style photo. | 97.5% (2,273) | 3 |
| `gender` | Perceived gender presentation of the person. | 99.6% (2,322) | 2 |
| `age_group` | Visually estimated age bracket of the person. | 99.8% (2,326) | 3 |
| `style_category` | Primary style of the outfit. | 100.0% (2,331) | 14 |
| `style_detail` | Refinement of the style in a few words, e.g. 'Relaxed weekend minimalism'. Null if not needed. | 85.6% (1,996) | 1,749 |
| `aesthetic_tags` | Named aesthetics or micro-trends that the outfit clearly represents. Empty list if none. | 25.9% (603) | 19 |
| `aesthetic_other` | A clearly represented aesthetic that is not in the list, in one to three words. Null if none. | 9.5% (222) | 115 |
| `focal_garment_index` | Position (starting at 1) in the garments list of the piece that draws the eye most. Null if no piece stands out. | 94.2% (2,195) | 7 |
| `layering_complexity` | Number of visible clothing layers on the upper body, from 1 (single layer) to 5 (heavy layering). | 100.0% (2,331) | 4 |
| `overall_fit` | Overall fit of the outfit. | 99.4% (2,318) | 4 |
| `silhouette` | Overall outline of the outfit. | 94.7% (2,208) | 7 |
| `color_palette_type` | Overall color character of the outfit. | 99.0% (2,307) | 5 |
| `color_contrast_strategy` | How the colors of the outfit are combined. | 99.4% (2,317) | 6 |
| `occasion` | Most likely occasion the outfit is meant for. 'Unclear' if the images and text give no indication. | 97.2% (2,266) | 6 |
| `setting` | Setting or background of the photos. | 99.0% (2,307) | 5 |
| `season` | Season suggested by the clothing and the surroundings. 'Unclear' if they give no indication. | 80.6% (1,879) | 4 |
| `weather` | Weather visible in the photos. 'Not visible' for indoor photos and whenever sky or conditions cannot be seen. | 25.5% (594) | 4 |
| `hair_length` | Hair length of the person. | 93.9% (2,189) | 4 |
| `hair_texture` | Hair texture of the person. | 92.6% (2,158) | 4 |
| `hair_style_type` | How the hair is worn. | 94.8% (2,209) | 8 |
| `hair_color` | Hair color of the person. | 93.8% (2,186) | 7 |
| `hair_parting` | How the hair is parted. | 87.9% (2,048) | 5 |
| `hair_finish` | Styling finish of the hair. | 92.7% (2,162) | 5 |
| `makeup_style` | Makeup style of the person. | 87.1% (2,031) | 5 |
| `brand_mentions` | Brands of this outfit that are named in the post title, text, tags, image captions or link texts. Do not infer brands from appearance. Empty list if none. | 50.1% (1,167) | 659 |
| `price_segment` | Price segment suggested by the named brands or the text. 'Unknown' without such evidence. | 42.1% (982) | 3 |
| `unlisted_values` | Attributes of this outfit or its garments for which no listed value describes what is visible well, with the term you would use. The attribute itself still gets the closest listed value. Use aesthetic_other, not this list, for aesthetics. Empty list if the listed values fit. | 13.2% (307) | 209 |
| `record_id` | Stable id derived from the post URL, the image hashes and the position of the outfit in the post. | 100.0% (2,331) | 2,331 |
| `schema_version` | Version of the record schema. | 100.0% (2,331) | 2 |
| `model` | Language model that produced the record. | 100.0% (2,331) | 4 |
| `extraction_hash` | Hash of the prompt, response schema, model settings and image preprocessing. Records with the same hash were extracted under the same conditions. | 100.0% (2,331) | 15 |
| `vocabulary_version` | Version of the fixed lists offered to the model (YYYY-MM-DD): the day of the latest change in config/vocabularies.toml. Missing in records before schema 2.1. | 37.0% (863) | 2 |
| `date_scraped` | UTC date of the extraction (YYYY-MM-DD). | 100.0% (2,331) | 25 |
| `published_date` | Publish date of the post from its feed (YYYY-MM-DD). | 100.0% (2,331) | 109 |
| `source_id` | Domain of the blog, without www. | 100.0% (2,331) | 63 |
| `source_country` | ISO 3166-1 alpha-2 country of the blog. Null if unknown. | 98.9% (2,306) | 10 |
| `source_country_basis` | How the country was determined: model (language model with web search), domain (country-code top-level domain), feed_language (region of the RSS language tag) or unknown. | 100.0% (2,331) | 3 |
| `source_region` | Region derived from source_country. | 98.9% (2,306) | 4 |
| `source_language` | Language of the blog from its feed (ISO 639-1). | 100.0% (2,331) | 4 |
| `post_url` | URL of the post. | 100.0% (2,331) | 658 |
| `canonical_url` | Canonical URL declared by the post page. | 55.0% (1,281) | 331 |
| `post_title` | Title of the post. | 100.0% (2,331) | 657 |
| `post_tags` | Categories and tags of the post from its feed. | 99.2% (2,313) | 1,639 |
| `shopping_link_count` | Number of links to shops or affiliate networks in the post. | 100.0% (2,331) | 52 |
| `outfit_colors` | Primary colors of the clothing and footwear, in the order of the garments list. | 99.0% (2,307) | 21 |

**Garments**

| Category | Items | Outfits with this category |
|---|---|---|
| Top | 1,999 | 75.8% (1,767) |
| Bottom | 1,687 | 72.2% (1,683) |
| Dress/One-piece | 361 | 15.5% (361) |
| Outerwear | 852 | 35.2% (821) |
| Footwear | 1,495 | 64.0% (1,492) |
| Bag | 722 | 30.7% (716) |
| Headwear | 165 | 7.1% (165) |
| Eyewear | 503 | 21.5% (502) |
| Jewelry | 1,831 | 48.2% (1,124) |
| Belt | 284 | 12.1% (283) |
| Scarf/Neckwear | 271 | 11.5% (269) |
| Hair accessory | 43 | 1.8% (43) |
| Hosiery | 140 | 5.9% (137) |
| Other | 191 | 6.9% (162) |

Most frequent garment types: Trousers (696), Jeans (568), Earrings (554), Sweater (481), Necklace (430), T-shirt (411), Button-up shirt (396), Dress (351), Ankle boots (327), Bracelet (321), Ring (307), Belt (284), Heels/Pumps (283), Sneakers (265), Sunglasses (264).
<!-- DATASET_OVERVIEW_END -->

## Pipeline Architecture

```mermaid
sequenceDiagram
    participant Action as GitHub Actions
    participant Run as main.py / pipeline.py
    participant Reg as sources.py
    participant Feeds as feeds.py
    participant Page as crawl.py / content.py
    participant Img as images.py
    participant Claude as Claude API
    participant Store as storage.py / state.py

    Action->>Run: Pipeline run (Tuesdays and Fridays, 02:07 Europe/Berlin)
    Run->>Reg: Load the source registry (seed it from the legacy records if empty)
    Run->>Feeds: Fetch the feeds of active and probation sources
    Feeds-->>Run: Selected posts (new posts and posts due for a retry)
    loop For each post
        Run->>Page: Article content (from the feed, or the page rendered by crawl4ai)
        Page-->>Run: Text, image candidates, links, canonical URL
        Run->>Img: Download, size filter, dHash deduplication
        Img-->>Run: Up to 8 new images
        Run->>Claude: One request with all images and the post text
        Claude-->>Run: Outfits grouped by person, rejected images
        Run->>Store: Records, post state, image state, registry
    end
    Run->>Reg: Apply the lifecycle rules
    Action->>Action: Update the README overview, commit data/
```

## Sources and Post Selection

- **Registry.** The blogs are listed in `data/state/sources.json`. Nothing is curated by hand: the registry is seeded once from the domains of the legacy records, extended weekly by discovery, and maintained by fixed rules (see [Source Lifecycle](#source-lifecycle)).
- **Feeds.** Each run fetches the RSS or Atom feeds of the active sources and of the sources on probation. Posts published within the last 30 days that have not been processed yet are candidates. Posts whose title or tags indicate other topics (books, recipes, podcasts, interiors, giveaways, skincare, gift guides) are skipped.
- **Selection.** At most 3 posts per source and 40 posts per run, of which at most 10 come from sources on probation. The sources take turns: in the first round each source contributes its oldest post, oldest posts first. In the second and third rounds the sources with the higher recent yield (share of the last 6 processed posts that produced an outfit) come first; a source below 50% contributes no further post, and a source with fewer than 4 processed posts ranks as 50%. A post that appears in the feeds of two sources is selected once.
- **Content.** If the feed contains the full post with images, it is used directly; otherwise `crawl4ai` renders the post page. The article element is selected from the page, so that header, sidebar, related posts, share buttons and shop widgets are left out. Generic selectors are tried first, then the post containers of the Showit and Elementor site builders; if none matches, the whole page is used.
- **Old images and republished posts.** Images uploaded more than 12 months before the publish date (WordPress upload paths) are not analyzed, because their outfits would be dated wrongly. If most dated images of an article are that old, the post is skipped as republished. If the whole page had to be used, old header and sidebar images are common, so such a post is skipped only if no other image remains.
- **Images.** At most 15 candidates per post are downloaded. The pipeline corrects the EXIF orientation, discards images with a shorter side below 400 px or a banner shape, and removes duplicates with a perceptual hash (dHash), within the post and against all images analyzed before. At most 8 images go to the model.
- **Extraction.** One Claude request per post contains all images and the post text. The model groups the images that show the same person in the same outfit and returns one outfit per person and outfit; images without an outfit are listed with a reason. Brand names are kept only if they appear in the post's text, captions or link texts. Outfits of children and teenagers are not stored. A test run on 2026-12-27 with 33 requests cost about 2.10 US dollars at the list prices of `claude-sonnet-5-6`; two runs a week cost about 18 US dollars per month.

## Source Lifecycle

| Transition | Rule |
|---|---|
| Admission | The feed is found and has at least 2 posts in the last 60 days. Legacy sources with at least 5 legacy records start as `active`, all others on `probation`. |
| Not admitted | A site that blocks automated requests (HTTP 401 or 403) or has no feed is `rejected`. An unreachable site is `broken`. A feed with fewer than 2 posts in 60 days is `dormant`. |
| `probation` to `active` | At least 2 of the first 4 processed posts produced an outfit. |
| `probation` to `rejected` | 3 of the first 4 processed posts produced no outfit. |
| `active` to `retired` | Fewer than 25% of the last 12 processed posts produced an outfit. |
| To `dormant` | No post for more than 90 days. |
| Back from `dormant` | At least 2 posts in the last 60 days, checked weekly. The source returns to its previous status. |
| To `broken` | The feed failed on 7 consecutive pipeline runs (about three and a half weeks). It is checked weekly and returns to its previous status when the feed works again. |
| Same feed | A source whose feed is the feed of another source, for example a second domain of the same blog, is `rejected`, at admission and after every run. Of the sources already in the registry, the one on the feed's own domain is kept. |

Further rules:
- Known domains are never proposed again, so `rejected` and `retired` sources stay out.
- At most 60 sources are `active` or on `probation` at the same time, and at most 10 new sources are admitted per week.
- The country of a source comes from Claude with web search where available, otherwise from a country-code domain or from the region of the feed's language tag. The field `source_country_basis` records which.

## Record Schema 2.0

Each record describes one outfit of one person in one post. The models are defined in [src/schema.py](src/schema.py); the field table in the [Dataset Overview](#dataset-overview) lists every field with its description.

- **Outfit attributes:** framing, photo context (blogger or private person, brand campaign, editorial), gender, age group, style category and aesthetic tags, overall fit, silhouette, color palette and contrast, occasion, setting, season, weather, hair and makeup.
- **Garments:** one entry per garment, shoe and accessory with type and derived category, description, primary and secondary color, pattern, material, fit, length, neckline, rise, leg shape, finish and design details.
- **Fixed vocabularies:** all attributes except the free-text details use fixed lists of values. Absence is explicit: "Not visible" for attributes of the photo, "Not applicable" for garment attributes that do not apply to the item. The lists and their history are kept in [config/vocabularies.toml](config/vocabularies.toml) (see [Vocabularies](#vocabularies)).
- **Provenance:** record id, schema version, model, extraction hash (prompt, schema and model settings), scrape and publish dates, source domain, country and language, post URL, title and tags, and the dHash and size of each image. Image URLs are not stored.
- **Unlisted values (schema 2.1):** where no listed value describes an attribute well, Claude still uses the closest value and names the term it would use (`unlisted_values`, field and term). Each record states the version of the lists it was extracted with (`vocabulary_version`, the day of the latest change of the lists). Records of schema 2.0 have neither field; the switch to schema 2.1 changed the extraction hash.

**Legacy records.** The records collected before the switch to schema 2.0 use schema 1.x. They were taken from blog homepages without deduplication and without publish dates, and many describe the same photos repeatedly. They remain unchanged in `data/` and are reported separately in the overview.

**Model changes.** Until 2026-11-03 the records were extracted by `gemini-2.5-flash` (thinking budget 2048 tokens, temperature 0.2), which Google retires in the Gemini API on 2026-12-01. The records of 2026-11-06 were extracted by `gemini-3.5-flash-lite`, which was replaced after this one run. The following records, until 2026-12-27, were extracted by `gemini-3.8-flash` (thinking level `LOW`). Later records are extracted by `claude-sonnet-5-6` of Anthropic (effort `low`), with the same prompt and lists. The fields `model` and `extraction_hash` separate the records of the four models; a change of a value at one of these dates can be an effect of the model. The requests with web search of the source discovery and the vocabulary review write no records; they use the same model (until 2026-12-27 `gemini-3.5-flash-lite` with Google Search).

## Vocabularies

The fixed lists of values are kept in [config/vocabularies.toml](config/vocabularies.toml), one list per attribute group (35 lists, 352 values on 2026-10-11). They are slowly changing dimensions: every value has the day from which it is offered to Claude (`added`), and a value that is no longer offered keeps its entry with the day of its retirement (`retired`), so the file shows which values were valid at any time. `src/schema.py` builds the response schema from the active values; a change of the file therefore changes the extraction hash of the following records.

- **Values are permanent.** A value is never renamed and never reused for another meaning; a changed meaning needs a new value.
- **Splits keep the series comparable.** A value that refines an existing value names it as `parent`, so that series can be summed up to the earlier values.
- **Every change is logged** in the table below with its date.

**Monthly review.** On the first day of every month, `vocabulary_review.yml` runs [src/vocabulary_review.py](src/vocabulary_review.py), which checks whether 26 of the lists are up to date. Framing, photo context, gender, age group, season, weather, price segment, the rejection reasons and the garment categories are classification frames and are changed by hand only. Claude classifies every outfit with the closest listed value, so a term that a list lacks does not show up in the data by itself; the review therefore uses two sources:

1. **Research:** Claude with web search checks the lists in five requests (garment types; colors, patterns, materials and surface details; cut and fit; styles, aesthetics, color strategies, occasions and settings; hair and makeup). It proposes terms that are established in fashion writing of the last 24 months or clearly emerging in the last 12 months and identifiable in outfit photos, and values that are no longer in use. A proposal needs sources from at least two websites, must not duplicate or reuse a value, and names the value it refines as `parent`; at most three proposals per list. Proposed additions with fewer sources are searched once more for further sources (one request per group).
2. **Data:** the records of the last 90 days. The terms that Claude named as missing (`unlisted_values`), the aesthetics outside the list (`aesthetic_other`) and the descriptions of garments of the type "Other" are counted per outfit and blog and given to the research as hints; terms with at least 10 outfits from 3 blogs that the research does not add are listed in the report. The report also names values with at least 60 % of the observations of their list (candidates for a split), values without observations in the window, and the shares of "Other" and "Unclear".

The valid additions are written to `config/vocabularies.toml` (with the day of the review as `added`) and to the change log, and the workflow opens or updates a pull request with the report as its description; nothing changes until it is merged. Retirements and splits are reported only and carried out by hand. Without proposed changes, the report is in the job summary of the workflow run. The review sends five to ten requests with web search per month.

A change of the lists changes the response schema, but not `SCHEMA_VERSION`: the records state the version of the lists in `vocabulary_version`, and the schema snapshot test names the lists of the fields, not their values.

| Date | List | Change |
|---|---|---|
| 2026-10-11 | all | Lists of schema 2.0 (35 lists, 352 values). |
| 2026-11-24 | `aesthetic_tag` | Added "Boho chic": Boho chic has experienced a prominent high-fashion revival and widespread adoption in recent trend cycles. |
| 2026-11-24 | `garment_type` | Added "Gloves": Leather and statement gloves have emerged as a major accessory trend featured prominently in recent runway collections and fashion media. |
| 2026-11-24 | `garment_type` | Added "Headphones": Over-ear and wired headphones have become prominent style accessories and streetwear staples widely documented in recent trend reports. |
| 2026-11-24 | `pattern` | Added "Houndstooth" (refines Plaid/Check): Houndstooth is a distinct duotone geometric check pattern that has re-emerged as a major staple in contemporary fashion collections and street style. |
| 2026-11-24 | `finish` | Added "Washed" (refines Matte): A washed finish provides a relaxed, sun-faded, or vintage surface texture that is heavily featured across modern casual garments and denim. |
| 2026-11-24 | `rise` | Added "Ultra high-rise" (refines High-rise): Ultra high-rise is an established term in contemporary fashion and retail for waistlines sitting significantly above the natural waist. |
| 2026-11-24 | `aesthetic_tag` | Added "Gothic": Gothic fashion and dark romantic aesthetics have established a strong resurgence across mainstream runways and trend reports over the past year. |
| 2026-11-24 | `hair_style_type` | Added "Hollywood waves" (refines Down): Hollywood waves are a prominent and established styling choice for hair worn down in contemporary fashion photography. |
| 2026-11-24 | `makeup_style` | Added "Clean girl makeup" (refines Natural/Minimal): Clean girl makeup represents a distinct, polished refinement of the natural and minimal category widely documented across fashion blogs. |
| 2026-12-02 | `garment_type` | Added "Camp shirt" (refines Button-up shirt): Camp shirts are a widespread distinct style of casual open-collar button-up shirts established in modern fashion. |
| 2026-12-02 | `garment_type` | Added "Corset top": Corset tops are a prominent structured top style widely featured in contemporary collections and retail categories. |
| 2026-12-02 | `neckline` | Added "Tie-neck": Tie-neck blouses and tops featuring bow or scarf details are widely established in recent fashion collections and styling reports. |
| 2026-12-02 | `neckline` | Added "Camp collar": Camp collar shirts have become a prominent staple in casual and resort wear across contemporary collections. |
| 2026-12-02 | `rise` | Added "Super high-rise" (refines High-rise): Super high-rise is an established refinement of high-rise denim and trousers frequently highlighted in retail trend reports. |
| 2026-12-02 | `aesthetic_tag` | Added "Avant-garde": Established aesthetic tag representing experimental, artistic, and deconstructed designs that push traditional fashion boundaries. |
| 2026-12-02 | `hair_style_type` | Added "Bubble braid" (refines Ponytail): Bubble braids have become a prominent modern hairstyle featuring sectioned ponytails. |
| 2026-12-02 | `makeup_style` | Added "Latte makeup" (refines Natural/Minimal): Latte makeup is a trending neutral, bronzed aesthetic that refines the natural makeup category. |
| 2027-01-01 | `garment_type` | Added "Fleece jacket" (refines Other jacket): Fashion and retailer style guides treat it as a distinct, visually identifiable jacket with a current revival, and the dataset hints show it missing (4 outfits, 2 blogs). |
| 2027-01-01 | `base_color` | Added "Teal/Turquoise": Teal appears in 2026 color trend coverage, and this blue-green range, also named as missing in the dataset, has no clear home between Blue and Green. |
| 2027-01-01 | `base_color` | Added "Chartreuse/Lime" (refines Green): Chartreuse is reported as a 2026 trend color and is visibly distinct from other greens and from Yellow. |
| 2027-01-01 | `pattern` | Added "Gingham" (refines Plaid/Check): Gingham is an established, easily recognized check that is reported as a 2026 trend. |
| 2027-01-01 | `material` | Added "Chiffon/Organza": These light, translucent fabrics appear in 2026 fabric trend reports and are not covered by any current material. |
| 2027-01-01 | `design_detail` | Added "Peplum": Peplums featured in Fall/Winter 2026 collections and no current detail describes them. |
| 2027-01-01 | `design_detail` | Added "Ruching": Ruching is a visible gathering technique used in 2026 trend writing and differs from Ruffles and Pleats. |
| 2027-01-01 | `aesthetic_tag` | Added "Poetcore": This emerging bookish, romantic look is recognisable from soft blouses, knitwear, relaxed tailoring and literary accessories, and is softer and less campus-bound than Dark academia. |
| 2027-01-01 | `hair_length` | Added "Buzz cut/Shaved" (refines Short): Shaved heads and buzz cuts are covered as a 2026 trend, are easy to see in photos, and match the dataset's Bald and Buzz cut hints. |
| 2027-01-01 | `hair_style_type` | Added "Locs/Twists": Locs and twists are established, visually distinct styles that Braid does not accurately describe. |
| 2027-01-01 | `hair_style_type` | Added "Pigtails": Two-sided styles appeared in fall 2026 runway coverage and are not accurately described by the single Ponytail value. |
| 2027-01-01 | `makeup_style` | Added "Bold blush": Blush-led looks are emerging in 2027 forecasts and none of the current values captures them, although 'Bold blush' is my descriptive label rather than a confirmed quote from these sources. |

## Data and State Files

| Path | Content |
|---|---|
| `data/YYYY/MM/fashion_analytics_YYYY-MM-DD.json` | Records of one UTC day |
| `data/state/sources.json` | Source registry |
| `data/state/posts.json` | Processed posts with status and attempts |
| `data/state/images.json` | dHashes of all analyzed images |
| `data/state/run_log.jsonl` | One line per pipeline run or weekly maintenance run, with counters and token usage. Pipeline runs also record the posts that were due before the selection caps (`posts_due`, `sources_with_due_posts`); maintenance runs record each discovery search with its focus, candidates and admitted sources, and the beginning of the answer if it named no blog (`searches`). |

The state files have a version key and one entry per line, and they are written atomically after every post.

## Workflows

| Workflow | Schedule | Purpose |
|---|---|---|
| `daily_scraper.yml` | Tuesdays and Fridays, 02:07 Europe/Berlin | Runs the pipeline, updates the overview and commits `data/` and `README.md` |
| `source_discovery.yml` | Sundays, 12:00 UTC | Re-checks dormant and broken sources, looks up countries, discovers new blogs and commits `data/state/` |
| `vocabulary_review.yml` | First day of every month, 12:17 UTC | Checks whether the fixed lists are up to date and opens a pull request with the proposed additions (see [Vocabularies](#vocabularies)) |
| `email_notify.yml` | After data commits | Posts a commit comment that mentions the repository owner |
| `ci.yml` | Pull requests, pushes to `main` | Lint, tests and commit message checks |

The two data workflows share a concurrency group, so they never push at the same time, and they pull with rebase and retry before pushing. Processed posts are committed even if a later step of the run fails.

Manual runs (`workflow_dispatch`) accept a `mode`:
- `normal`: same as the scheduled run.
- `shadow`: runs on a copy of the state in a temporary folder and uploads it as an artifact; nothing is committed. Shadow runs use the same API key and quota as the scheduled runs.
- `dry-run` (`daily_scraper.yml` only): no model calls; uploads a report of the selected posts and images.

`vocabulary_review.yml` also accepts `research`: turned off, the review evaluates the data only, without Claude. Its `shadow` mode uploads the report and the proposed changes instead of opening a pull request.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | none | Key of the Claude API (required) |
| `CLAUDE_MODEL` | `claude-sonnet-5-6` | Model for the extraction, stored in every record, and for the requests with web search (source discovery, vocabulary review) |
| `MAX_POSTS_PER_RUN` | 40 | Posts per pipeline run |
| `MAX_POSTS_PER_SOURCE` | 3 | Posts per source and run |
| `MAX_PROBATION_POSTS_PER_RUN` | 10 | Posts from sources on probation per run |
| `MAX_IMAGES_PER_POST` | 8 | Images per Claude request |
| `MAX_CLAUDE_CALLS_PER_RUN` | 50 | Claude requests per pipeline run, including retries |
| `FEED_LOOKBACK_DAYS` | 30 | Age limit of new posts; unfinished posts are given up after this period |

Fixed thresholds, such as the lifecycle rules, are constants in the modules that use them.

## Running Locally

```bash
uv sync
uv run playwright install chromium                    # browser for crawl4ai, once
uv run python src/main.py --dry-run --max-posts 20    # no model calls, writes a report
uv run python src/main.py --max-posts 5               # processes 5 posts
uv run python src/discovery.py                        # weekly maintenance
```

Local runs write to `~/Downloads/style_dataset/` unless `--output-dir` is given; in GitHub Actions they write to `data/`. `--source DOMAIN` restricts a pipeline run to one or more sources. `scripts/try_extraction.py` runs the extraction on a fixed set of posts and writes an HTML review sheet.

## Dependency Management

This project uses [uv](https://docs.astral.sh/uv/) with a lockfile for reproducible builds.

1. **Dependencies**: `pyproject.toml` declares the direct dependencies; development tools (pytest, ruff) are in the `dev` dependency group.
2. **Lockfile**: `uv.lock` pins the complete dependency tree. After changing `pyproject.toml`, run `uv lock` and commit both files.
3. **Automated Updates**: Dependabot (`.github/dependabot.yml`) checks weekly for updates of the Python dependencies (`uv` ecosystem, updating `pyproject.toml` and `uv.lock` together) and of the GitHub Actions, each grouped into a single pull request.

## Continuous Integration

The `CI` workflow (`.github/workflows/ci.yml`) runs on every pull request and on pushes to `main`:

| Job | Checks |
|---|---|
| `Lint` | `uv.lock` matches `pyproject.toml`; `ruff check`; `actionlint` (including `shellcheck`) on the workflow files |
| `Tests` | The tests in `tests/` on Python 3.11 and 3.14. They run offline, with fakes for the web, the browser and the Claude API, and also check that every module in `src/` and `scripts/` imports with the locked dependencies. |
| `Conventional Commits` | Every commit of a pull request follows the Conventional Commits format (pull requests only) |
| `CI passed` | Succeeds only if all jobs above succeeded or were skipped; use it as the single required status check in the branch protection of `main` |

Run the Python checks locally before pushing:
```bash
uv lock --check
uv run ruff check .
uv run pytest
```

## Setup

1. Add the repository secret `ANTHROPIC_API_KEY` under **Settings > Secrets and variables > Actions**. For local runs, put it into a `.env` file.
2. Allow workflows to push to the repository under **Settings > Actions > General > Workflow permissions**, and allow GitHub Actions to create and approve pull requests, so that the vocabulary review can open its pull request.
3. The first pipeline run seeds the source registry from the legacy records, which takes about a minute.

Copyright (c) 2026 Conrad Kleinn. All rights reserved.
