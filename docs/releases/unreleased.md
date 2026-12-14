# Unreleased: changes since v2026.09.30

The next release changes the shape of both Items and the Collection. Each section below separates breaking changes (fields removed, moved or narrowed, which may require client updates) from non-breaking changes (additions and refinements):

[TOC]

---

## Item Updates

### Breaking changes

#### `s2:*` properties replaced by standard fields

The processing time, the snow percentage and the 11 scene-classification percentages now use standard STAC fields. Every class percentage goes into one `statistics` object, keyed by the class name without the `s2:` prefix or the `_percentage` suffix.

| v2026.09.30 | Next release |
| --- | --- |
| `s2:generation_time` | `processing:datetime` |
| `s2:snow_ice_percentage` | `eo:snow_cover` |
| `s2:<class>_percentage` (11 fields) | `statistics.<class>` |

v2026.09.30:

```json
"properties": {
  "s2:generation_time": "2026-08-24T03:05:07.000000Z",
  "s2:snow_ice_percentage": 0.0,
  "s2:water_percentage": 1.395032,
  "s2:vegetation_percentage": 0.0,
  "s2:not_vegetated_percentage": 0.0,
  "s2:thin_cirrus_percentage": 0.422606,
  "s2:cloud_shadow_percentage": 0.002113,
  "s2:high_proba_clouds_percentage": 92.136657,
  "s2:medium_proba_clouds_percentage": 6.04359,
  "s2:nodata_pixel_percentage": 0.0,
  "s2:unclassified_percentage": 0.0,
  "s2:degraded_msi_data_percentage": 0.0,
  "s2:saturated_defective_pixel_percentage": 0.0
}
```

Next release:

```json
"properties": {
  "processing:datetime": "2026-08-24T03:05:07.000000Z",
  "eo:snow_cover": 0.0,
  "statistics": {
    "water": 1.395032,
    "vegetation": 0.0,
    "not_vegetated": 0.0,
    "thin_cirrus": 0.422606,
    "cloud_shadow": 0.002113,
    "cast_shadow": 0.0,
    "high_proba_clouds": 92.136657,
    "medium_proba_clouds": 6.04359,
    "nodata_pixel": 0.0,
    "unclassified": 0.0,
    "degraded_msi_data": 0.0,
    "saturated_defective_pixel": 0.0
  }
}
```

These `s2:*` properties are unchanged: `s2:tile_id`, `s2:processing_baseline`, `s2:product_uri`, `s2:product_type`, `s2:datatake_id`, `s2:datatake_type`, `s2:datastrip_id` and `s2:reflectance_conversion_factor`.

#### Dark-features / cast-shadow percentage

Items now carry one of these two keys, depending on the baseline:

| Baseline | Key |
| --- | --- |
| 05.10 or earlier | `statistics.dark_features` |
| 05.11 or later | `statistics.cast_shadow` |

#### Asset hrefs are HTTPS, with S3 as an alternate

Every asset's `href` is now the bucket's public HTTPS URL. The `s3://` URI moves to `alternate.s3.href`, following the [Alternate Assets extension](https://github.com/stac-extensions/alternate-assets) v1.2.0, which is added to `stac_extensions`.

v2026.09.30:

```json
"red": {
  "href": "s3://e84-earth-search-sentinel-data/sentinel-2-c1-l2a/19/T/DJ/2026/8/S2A_T19TDJ_20260823T153829_L2A/B04.tif",
  "storage:refs": ["earthsearch"],
  ...
}
```

Next release:

```json
"red": {
  "href": "https://e84-earth-search-sentinel-data.s3.us-west-2.amazonaws.com/sentinel-2-c1-l2a/19/T/DJ/2026/8/S2A_T19TDJ_20260823T153829_L2A/B04.tif",
  "alternate:name": "HTTPS",
  "alternate": {
    "s3": {
      "href": "s3://e84-earth-search-sentinel-data/sentinel-2-c1-l2a/19/T/DJ/2026/8/S2A_T19TDJ_20260823T153829_L2A/B04.tif",
      "alternate:name": "S3"
    }
  },
  "storage:refs": ["earthsearch"],
  ...
}
```

### Non-breaking changes

#### Pixel statistics on band assets

The 12 reflectance bands, `aot` and `wvp` carry a `statistics` object, computed from the COG. The values are raw digital numbers, before `raster:scale` and `raster:offset` are applied. For example, the mean below is 6732.5665 × 0.0001 − 0.1 ≈ 0.573 reflectance.

```json
"red": {
  "data_type": "uint16",
  "raster:scale": 0.0001,
  "raster:offset": -0.1,
  "statistics": {
    "minimum": 1181.0,
    "maximum": 13998.0,
    "mean": 6732.5665,
    "stddev": 1768.1711,
    "valid_percent": 100.0
  },
  ...
}
```

#### Band wavelengths and widths are per satellite

`eo:center_wavelength` and `eo:full_width_half_max` now come from the SentiWiki spectral tables for the satellite that captured the scene (S2A, S2B or S2C), not from one shared set of values. The [full table](#band-values-by-satellite) is below.

v2026.09.30:

```json
"red": {
  "eo:common_name": "red",
  "eo:center_wavelength": 0.665,
  "eo:full_width_half_max": 0.038,
  ...
}
```

Next release (S2A):

```json
"red": {
  "eo:common_name": "red",
  "eo:center_wavelength": 0.6646,
  "eo:full_width_half_max": 0.031,
  ...
}
```

#### Extension Version Changes

**Changed.**

- The Processing extension goes from v1.1.0 to v1.3.0, the first version that defines `processing:datetime`.
- The Alternate Assets extension v1.2.0 is added.

v2026.09.30:

```json
"stac_extensions": [
  "https://stac-extensions.github.io/eo/v2.0.0/schema.json",
  ...
  "https://stac-extensions.github.io/processing/v1.1.0/schema.json",
  ...
]
```

Next release:

```json
"stac_extensions": [
  "https://stac-extensions.github.io/alternate-assets/v1.2.0/schema.json",
  "https://stac-extensions.github.io/eo/v2.0.0/schema.json",
  ...
  "https://stac-extensions.github.io/processing/v1.3.0/schema.json",
  ...
]
```

---

## Collection Updates

### Breaking changes

#### `summaries.bands` replaced by top-level `bands`

The band list is now the STAC 1.1 top-level `bands` array. Wavelength and width are no longer listed at the Collection level, because they now differ by satellite.

v2026.09.30:

```json
"summaries": {
  "bands": [
    {"name": "coastal", "eo:common_name": "coastal",
     "eo:center_wavelength": 0.443,
     "eo:full_width_half_max": 0.027},
    ...
  ]
}
```

Next release:

```json
"bands": [
  {"name": "B01", "description": "Coastal aerosol (band 1)",
   "eo:common_name": "coastal", "gsd": 60},
  {"name": "B02", "description": "Blue (band 2)",
   "eo:common_name": "blue", "gsd": 10},
  ...
]
```

#### Wavelengths removed from `item_assets`

For the same reason, the 12 reflectance-band entries in `item_assets` no longer carry `eo:center_wavelength` or `eo:full_width_half_max`. Read them from the Item.

v2026.09.30:

```json
"item_assets": {"red": {
  "eo:common_name": "red",
  "eo:center_wavelength": 0.665,
  "eo:full_width_half_max": 0.038,
  "name": "B04",
  ...
}}
```

Next release:

```json
"item_assets": {"red": {
  "eo:common_name": "red",
  "name": "B04",
  ...
}}
```

#### Spatial extent

The spatial extent's latitude range narrows from ±90° to ±83°, to match the Sentinel-2 orbit.

```diff
- "bbox": [[-180, -90, 180, 90]]
+ "bbox": [[-180, -83, 180, 83]]
```

### Non-breaking changes

#### Render extension

There are now seven pre-built visualisations on the collection: `true-color`, `false-color`, `swir`, `agriculture`, `scene-classification`, `cloud-probability` and `snow-probability`.

```json
"renders": {
  "true-color": {
    "title": "True Color (B04, B03, B02)",
    "assets": ["red", "green", "blue"],
    "rescale": [[0, 0.6], [0, 0.6], [0, 0.6]],
    "color_formula": "Gamma RGB 2.0 Saturation 1.2 Sigmoidal RGB 4 0.3",
    "resampling": "bilinear",
    "minmax_zoom": [6, 14]
  },
  ...
}
```

#### Aggregations

There are now 12 aggregations for STAC API clients: `total_count`, `datetime_min`, `datetime_max`, and frequency distributions of datetime, cloud cover, platform, grid code, sun elevation, sun azimuth, and centroid geohash, geohex and geotile grids.

```json
"aggregations": [
  {"name": "total_count", "data_type": "integer"},
  {"name": "cloud_cover_frequency",
   "data_type": "frequency_distribution",
   "frequency_distribution_data_type": "numeric"},
  ...
]
```

#### SCL classes (Classification extension v2.0.0)

`item_assets.scl` lists all 12 scene-classification values, each with a name, title and colour hint.

```json
"scl": {
  "classification:classes": [
    {"value": 0, "name": "no_data", "title": "No data",
     "color_hint": "000000", "nodata": true},
    {"value": 1, "name": "saturated_or_defective",
     "title": "Saturated or defective", "color_hint": "FF0000"},
    {"value": 2, "name": "cast_shadows",
     "title": "Cast shadows", "color_hint": "2F2F2F"},
    ...
  ]
}
```

#### Collection-level `storage:schemes` and a `thumbnail` asset

The Collection declares the same `earthsearch` storage scheme the Items use, and gains a thumbnail asset with an HTTPS href and an S3 alternate. The Storage v2.0.0, File and Alternate Assets extensions are added to the Collection's `stac_extensions`.

```json
"storage:schemes": {
  "earthsearch": {
    "type": "aws-s3",
    "platform": "https://{bucket}.s3.{region}.amazonaws.com",
    "region": "us-west-2",
    "requester_pays": false,
    "bucket": "e84-earth-search-sentinel-data"
  }
}
```

```json
"assets": {
  "thumbnail": {
    "href": "https://e84-earth-search-sentinel-data.s3.us-west-2.amazonaws.com/sentinel-2-c1-l2a/thumbnail.jpg",
    "type": "image/jpeg",
    "roles": ["thumbnail"],
    "file:size": 478706,
    "file:checksum": "1220e47b1be373b2ea1e33712105f66f604d893a313c4319594478aef1bffacb9001",
    "storage:refs": ["earthsearch"],
    "alternate:name": "HTTPS",
    "alternate": {
      "s3": {
        "href": "s3://e84-earth-search-sentinel-data/sentinel-2-c1-l2a/thumbnail.jpg",
        "alternate:name": "S3"
      }
    }
  }
}
```

---

## Band values by satellite

Centre wavelength / full width at half maximum, in µm. The "Before" column is the single set of values every Item carried before this release, which is now removed.

| Asset (band) | Before (all) | S2A | S2B | S2C |
| --- | --: | --: | --: | --: |
| `coastal` (B01) | 0.443 / 0.027 | 0.4427 / 0.021 | 0.4423 / 0.020 | 0.4442 / 0.020 |
| `blue` (B02) | 0.49 / 0.098 | 0.4927 / 0.065 | 0.4923 / 0.065 | 0.4891 / 0.065 |
| `green` (B03) | 0.56 / 0.045 | 0.5599 / 0.035 | 0.559 / 0.035 | 0.5606 / 0.035 |
| `red` (B04) | 0.665 / 0.038 | 0.6646 / 0.031 | 0.6649 / 0.031 | 0.6665 / 0.031 |
| `rededge1` (B05) | 0.704 / 0.019 | 0.7041 / 0.015 | 0.7038 / 0.014 | 0.7071 / 0.016 |
| `rededge2` (B06) | 0.74 / 0.018 | 0.7405 / 0.013 | 0.7391 / 0.014 | 0.7411 / 0.016 |
| `rededge3` (B07) | 0.783 / 0.028 | 0.7828 / 0.019 | 0.7797 / 0.020 | 0.7847 / 0.020 |
| `nir` (B08) | 0.842 / 0.145 | 0.8328 / 0.118 | 0.8329 / 0.115 | 0.8346 / 0.114 |
| `nir08` (B8A) | 0.865 / 0.033 | 0.8647 / 0.020 | 0.864 / 0.021 | 0.8656 / 0.020 |
| `nir09` (B09) | 0.945 / 0.026 | 0.9451 / 0.020 | 0.9432 / 0.019 | 0.9472 / 0.020 |
| `swir16` (B11) | 1.61 / 0.143 | 1.6137 / 0.089 | 1.6104 / 0.093 | 1.612 / 0.090 |
| `swir22` (B12) | 2.19 / 0.242 | 2.2024 / 0.180 | 2.1857 / 0.181 | 2.1913 / 0.181 |
