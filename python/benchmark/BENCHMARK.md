# Django-Bolt Benchmark
Generated: Fri Nov 27 07:11:52 PM PKT 2026
Config: 8 processes × 1 workers | C=100 N=100000

## Root Endpoint Performance
  Reqs/sec    332898.80   24093.69  355486.87
  Latency      297.69us   270.29us     9.93ms
  Latency Distribution
     50%   220.00us
     75%   324.00us
     90%   472.00us
     99%     1.97ms

## 10kb JSON Response Performance
### 10kb JSON (Async) (/10k-json)
  Reqs/sec    190559.39   12817.89  208446.56
  Latency      523.17us   235.17us     6.92ms
  Latency Distribution
     50%   466.00us
     75%   616.00us
     90%   784.00us
     99%     1.71ms
### 10kb JSON (Sync) (/sync-10k-json)
 78991 / 100000 [====================================================================================================================================================================================================================================================================>---------------------------------------------------------------------]  78.99% 197077/s
  Reqs/sec    194672.31   13849.01  222412.54
  Latency      509.35us   247.05us     7.34ms
  Latency Distribution
     50%   437.00us
     75%   580.00us
     90%   790.00us
     99%     1.97ms

## Response Type Endpoints
### Header Endpoint (/header)
  Reqs/sec    264076.10   24562.83  297510.93
  Latency      375.33us   316.28us     7.23ms
  Latency Distribution
     50%   286.00us
     75%   387.00us
     90%   598.00us
     99%     2.38ms
### Cookie Endpoint (/cookie)
  Reqs/sec    276549.63   21792.92  306135.34
  Latency      358.74us   258.13us     5.10ms
  Latency Distribution
     50%   308.00us
     75%   385.00us
     90%   529.00us
     99%     2.15ms
### Exception Endpoint (/exc)
  Reqs/sec    241316.05   18981.39  272043.88
  Latency      411.41us   224.44us     6.20ms
  Latency Distribution
     50%   340.00us
     75%   465.00us
     90%   660.00us
     99%     1.71ms
### HTML Response (/html)
  Reqs/sec    299077.58   19719.27  322048.45
  Latency      329.60us   282.78us     7.44ms
  Latency Distribution
     50%   248.00us
     75%   363.00us
     90%   535.00us
     99%     2.13ms
### Redirect Response (/redirect)
### File Static via FileResponse (/file-static)
  Reqs/sec     70604.80    7481.84   80593.51
  Latency        1.41ms   646.35us    21.14ms
  Latency Distribution
     50%     1.25ms
     75%     1.70ms
     90%     2.22ms
     99%     3.94ms

## Native Static & Media File Serving
### Static 1KB CSS (GET /static/bench/asset_1k.css)
  Reqs/sec    166544.75    9729.86  178131.62
  Latency      597.60us   197.46us    10.14ms
  Latency Distribution
     50%   567.00us
     75%   671.00us
     90%   769.00us
     99%     1.35ms
### Static 1KB CSS (HEAD /static/bench/asset_1k.css)
  Reqs/sec    168292.37    7553.75  176418.63
  Latency      591.66us   162.53us     5.97ms
  Latency Distribution
     50%   528.00us
     75%   708.00us
     90%     0.85ms
     99%     1.31ms
### Static 100KB JS (GET /static/bench/asset_100k.js)
  Reqs/sec     91082.63    8543.86   98018.70
  Latency        1.09ms   435.87us    13.86ms
  Latency Distribution
     50%     1.03ms
     75%     1.34ms
     90%     1.53ms
     99%     2.55ms
### Static 404 miss (GET /static/bench/missing.css)
  Reqs/sec    189330.07    9545.51  199866.08
  Latency      525.33us   150.33us     4.96ms
  Latency Distribution
     50%   491.00us
     75%   609.00us
     90%   702.00us
     99%     1.25ms
### Media 1KB (GET /media/bench/upload_1k.bin)
  Reqs/sec    158155.60    6721.13  173179.88
  Latency      629.54us   171.35us     6.54ms
  Latency Distribution
     50%   559.00us
     75%   711.00us
     90%     1.02ms
     99%     1.58ms
### Media 100KB (GET /media/bench/upload_100k.bin)
  Reqs/sec     89454.02    7817.97   97650.37
  Latency        1.12ms   458.45us    15.79ms
  Latency Distribution
     50%     1.07ms
     75%     1.28ms
     90%     1.61ms
     99%     2.73ms

## Authentication & Authorization Performance
### Get Authenticated User (/auth/me) - accesses request.user, triggers DB query
  Reqs/sec     47340.81    1719.33   50361.99
  Latency        2.11ms   317.52us     7.58ms
  Latency Distribution
     50%     2.03ms
     75%     2.55ms
     90%     3.07ms
     99%     4.21ms
### Get Auth Context (/auth/context) validated jwt no db
  Reqs/sec    200929.84   28921.01  234074.65
  Latency      495.40us   262.02us     5.47ms
  Latency Distribution
     50%   421.00us
     75%   544.00us
     90%   749.00us
     99%     2.13ms

## Items GET Performance (/items/1?q=hello)
  Reqs/sec    284309.77   27156.95  320002.24
  Latency      345.59us   290.42us    12.02ms
  Latency Distribution
     50%   267.00us
     75%   365.00us
     90%   554.00us
     99%     2.24ms

## Items PUT JSON Performance (/items/1)
  Reqs/sec    239583.83   16832.80  265083.25
  Latency      414.26us   247.66us     5.74ms
  Latency Distribution
     50%   324.00us
     75%   469.00us
     90%   722.00us
     99%     2.11ms

## ORM Performance
Seeding 1000 users for benchmark...
Successfully seeded users
Validated: 10 users exist in database
### Users Full10 (Async) (/users/full10)
  Reqs/sec     20803.69     870.63   21937.19
  Latency        4.80ms   641.75us    15.32ms
  Latency Distribution
     50%     4.79ms
     75%     5.70ms
     90%     6.38ms
     99%     8.12ms
### Users Full10 (Sync) (/users/sync-full10)
 18746 / 100000 [============================================================>-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------]  18.75% 15595/s 00m05s
 77751 / 100000 [===========================================================================================================================================================================================================================================================>------------------------------------------------------------------------]  77.75% 15520/s 00m01s
  Reqs/sec     15490.96     938.18   18160.10
  Latency        6.45ms     2.42ms    28.95ms
  Latency Distribution
     50%     5.64ms
     75%     7.97ms
     90%    10.96ms
     99%    18.72ms
### Users Mini10 (Async) (/users/mini10)
 30751 / 100000 [===================================================================================================>--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------]  30.75% 25582/s 00m02s
 98991 / 100000 [=======================================================================================================================================================================================================================================================================================================================================>---]  98.99% 26016/s
  Reqs/sec     25987.83    1212.80   27500.89
  Latency        3.84ms   469.12us    12.69ms
  Latency Distribution
     50%     3.76ms
     75%     4.58ms
     90%     5.26ms
     99%     6.55ms
Cleaning up test users...

## Class-Based Views (CBV) Performance
### Simple APIView GET (/cbv-simple)
  Reqs/sec    231207.80   14938.48  255644.78
  Latency      430.51us   237.77us     8.30ms
  Latency Distribution
     50%   368.00us
     75%   482.00us
     90%   665.00us
     99%     1.78ms
### Simple APIView POST (/cbv-simple)
  Reqs/sec    199246.00   13114.36  218831.76
  Latency      499.44us   191.57us     5.90ms
  Latency Distribution
     50%   443.00us
     75%   585.00us
     90%   764.00us
     99%     1.52ms

## CBV Items - Basic Operations
### CBV Items GET (Retrieve) (/cbv-items/1)
  Reqs/sec    205334.47   18280.09  225826.74
  Latency      485.54us   206.38us     5.50ms
  Latency Distribution
     50%   450.00us
     75%   595.00us
     90%   747.00us
     99%     1.54ms
### CBV Items PUT (Update) (/cbv-items/1)
  Reqs/sec    185901.78   33745.94  204211.45
  Latency      517.76us   177.68us     5.75ms
  Latency Distribution
     50%   471.00us
     75%   590.00us
     90%   773.00us
     99%     1.48ms

## Form and File Upload Performance
### Form Data (POST /form)
  Reqs/sec    254511.51   15711.02  277928.18
  Latency      390.24us   246.91us     6.64ms
  Latency Distribution
     50%   322.00us
     75%   425.00us
     90%   612.00us
     99%     1.78ms
### File Upload (POST /upload)
  Reqs/sec    195986.98   15308.70  217801.56
  Latency      508.66us   226.02us     6.81ms
  Latency Distribution
     50%   450.00us
     75%   586.00us
     90%   793.00us
     99%     1.77ms
### Form Repeated Keys urlencoded (POST /form-list)
  Reqs/sec    225867.41   19333.85  265397.96
  Latency      440.26us   246.42us     8.97ms
  Latency Distribution
     50%   376.00us
     75%   488.00us
     90%   686.00us
     99%     1.69ms
### Form Repeated Keys multipart (POST /form-list)
  Reqs/sec    168395.64    7937.69  180410.65
  Latency      591.22us   159.68us     6.53ms
  Latency Distribution
     50%   549.00us
     75%   701.00us
     90%     0.88ms
     99%     1.47ms

## Django Middleware Performance
### Django Middleware + Messages Framework (/middleware/demo)
Tests: SessionMiddleware, AuthenticationMiddleware, MessageMiddleware, custom middleware, template rendering
 30496 / 100000 [==================================================================================================>---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------]  30.50% 10133/s 00m06s
 64747 / 100000 [=================================================================================================================================================================================================================>------------------------------------------------------------------------------------------------------------------]  64.75% 10088/s 00m03s
 94899 / 100000 [==========================================================================================================================================================================================================================================================================================================================>----------------]  94.90% 10070/s
  Reqs/sec     10071.76     716.80   11648.10
  Latency        9.92ms     2.31ms    33.55ms
  Latency Distribution
     50%    10.16ms
     75%    12.23ms
     90%    14.20ms
     99%    20.70ms

## Django Ninja-style Benchmarks
### JSON Parse/Validate (POST /bench/parse)
  Reqs/sec    267562.29   29001.91  288125.02
  Latency      371.93us   280.16us     6.45ms
  Latency Distribution
     50%   294.00us
     75%   389.00us
     90%   584.00us
     99%     2.02ms
## Union Response Performance
Polymorphic feed with tagged msgspec Struct union (PostActivity | CommentActivity | LikeActivity)

### Feed of 100 mixed union items (/feed)
 73751 / 100000 [====================================================================================================================================================================================================================================================>--------------------------------------------------------------------------------------]  73.75% 91990/s
 92755 / 100000 [===================================================================================================================================================================================================================================================================================================================>-----------------------]  92.75% 92515/s
  Reqs/sec     92734.42    4730.57   99731.34
  Latency        1.08ms   164.62us     7.16ms
  Latency Distribution
     50%     1.07ms
     75%     1.32ms
     90%     1.58ms
     99%     2.23ms

## Latency Percentile Benchmarks
Measures p50/p75/p90/p99 latency for type coercion overhead analysis

### Baseline - No Parameters (/)
  Reqs/sec    267379.62   27639.81  305503.87
  Latency      370.55us   334.69us     7.15ms
  Latency Distribution
     50%   256.00us
     75%   381.00us
     90%   683.00us
     99%     2.64ms

### Path Parameter - int (/items/12345)
  Reqs/sec    285807.70   23514.92  316812.61
  Latency      346.51us   278.86us     8.91ms
  Latency Distribution
     50%   257.00us
     75%   361.00us
     90%   587.00us
     99%     2.11ms

### Path + Query Parameters (/items/12345?q=hello)
 57748 / 100000 [==============================================================================================================================================================================================>-------------------------------------------------------------------------------------------------------------------------------------------]  57.75% 287398/s
  Reqs/sec    281232.45   22193.77  313080.42
  Latency      352.35us   276.62us     7.16ms
  Latency Distribution
     50%   270.00us
     75%   369.00us
     90%   584.00us
     99%     2.01ms

### Header Parameter (/header)
  Reqs/sec    269603.21   19178.38  296679.19
  Latency      368.26us   264.77us     6.31ms
  Latency Distribution
     50%   296.00us
     75%   391.00us
     90%   591.00us
     99%     2.08ms

### Cookie Parameter (/cookie)
  Reqs/sec    262296.64   22245.68  294513.70
  Latency      378.52us   282.86us     6.16ms
  Latency Distribution
     50%   289.00us
     75%   399.00us
     90%   623.00us
     99%     2.21ms

### Auth Context - JWT validated, no DB (/auth/context)
  Reqs/sec    199930.86   14974.78  222033.80
  Latency      499.29us   209.20us     5.26ms
  Latency Distribution
     50%   444.00us
     75%   584.00us
     90%   783.00us
     99%     1.74ms
