# Generating test data

qPlot can make QCoDeS databases full of invented data. Use them to learn qPlot,
or to see how it copes with a database of a certain size.

## Use a ready-made template

1. Choose **File → Test data → Generate test database**.
2. Set **Source** to **Bundled template** and choose one.
3. Choose where to save the **Output database**.
4. Select **Generate database**.

There are ten templates, from about 10 MB to 30 GB. All of them contain line
plots, heatmaps, 3D and complex measurements, and the larger ones add bigger
heatmaps. Large databases take a long time to make, so check that you have
plenty of free disk space.

| Template | Approximate size | Largest heatmap |
| --- | ---: | ---: |
| `qplot_test_db_01_10mb.csv` | 10 MB | 201 × 301 |
| `qplot_test_db_02_25mb.csv` | 25 MB | 301 × 451 |
| `qplot_test_db_03_50mb.csv` | 50 MB | 401 × 601 |
| `qplot_test_db_04_100mb.csv` | 100 MB | 551 × 851 |
| `qplot_test_db_05_250mb.csv` | 250 MB | 1001 × 1501 |
| `qplot_test_db_06_500mb.csv` | 500 MB | 1251 × 1901 |
| `qplot_test_db_07_1gb.csv` | 1 GB | 1801 × 2701 |
| `qplot_test_db_08_5gb.csv` | 5 GB | 5001 × 7501 |
| `qplot_test_db_09_10gb.csv` | 10 GB | 5601 × 8401 |
| `qplot_test_db_10_30gb.csv` | 30 GB | 11001 × 17001 |

## Design your own

You describe the runs in a CSV file, which you can edit in a spreadsheet.

1. Choose **File → Test data → Save example CSV template** and save a copy. To
   start from the ready-made templates instead, choose **Save bundled CSV
   templates**.
2. Edit the file.
3. Choose **Generate test database**, set **Source** to **My specification
   CSV**, and select your file.

### The CSV format

This example makes one run, with a line plot and a heatmap that share an axis:

```csv
run,kind,name,label,unit,setpoints,start,stop,points,paramtype
sweep,axis,bias,Bias,V,,-0.1,0.1,101,numeric
sweep,axis,gate,Gate,V,,-1,1,11,numeric
sweep,measurement,current,Current,nA,bias,,,,numeric
sweep,measurement,conductance,Conductance,uS,gate;bias,,,,numeric
```

Rows with the same `run` belong to the same run.

| Column | For an `axis` row | For a `measurement` row |
| --- | --- | --- |
| `name`, `label` | Required | Required |
| `unit` | Optional | Optional |
| `setpoints` | Leave blank | The axes, separated by semicolons, with the slowest first |
| `start`, `stop` | The range, as two different numbers | Leave blank |
| `points` | The number of points, at least 2 | Leave blank |
| `paramtype` | `numeric` or blank | `numeric`, `complex` or blank |

Each name must be unique within its run, and every axis must be used by at least
one measurement. The values themselves are sums of random sine waves.

## Use the command line

```console
qplot-generate-db --write-example test-runs.csv
qplot-generate-db test-runs.csv test-runs.db
```

| Option | Effect |
| --- | --- |
| `--write-example FILE` | Saves the example CSV file. |
| `--write-collection FOLDER` | Saves all ten templates. |
| `--overwrite` | Allows an existing output file to be replaced. |

!!! warning
    Replacing a file destroys what was in it. Never use the name of a real
    measurement database.

## If generation is refused

qPlot generates data only with these QCoDeS settings, which are the defaults:

- `dataset.raw_data_backend` is `sqlite_main_db`;
- `dataset.export_automatic` is false;
- `subscription.default_subscribers` is empty.

Close every program using the target before replacing it, or choose another
name. Some systems allow an idle database to be replaced while it is open.
