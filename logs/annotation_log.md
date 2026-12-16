## [10] gnomad_frequencies (`src/gnomad_frequencies.py --variants data/processed/lipid_varannot_variants.tsv.gz --output data/processed/lipid_gnomad_frequencies.tsv.gz --retries 10`)
- first run: 2026-12-16 14:55:04
- last run: 2026-12-16 15:39:30
- commit: `unknown`

Δ vs previous run (was `c5610de` (dirty)):
```diff
@@ -1,20 +1,37 @@
-[info]  2026-12-16 14:54:25 12628 unique variants in data/processed/lipid_annotated_variants.tsv.gz
-[info]  2026-12-16 14:54:28 exomes chr1: 388 of 1385 variants in gnomAD
-[info]  2026-12-16 14:54:30 exomes chr11: 108 of 569 variants in gnomAD
-[info]  2026-12-16 14:54:33 exomes chr16: 124 of 502 variants in gnomAD
-[info]  2026-12-16 14:54:35 exomes chr19: 16 of 20 variants in gnomAD
-[info]  2026-12-16 14:54:38 exomes chr2: 653 of 3315 variants in gnomAD
+[info]  2026-12-16 15:36:14 12677 unique variants in data/processed/lipid_varannot_variants.tsv.gz
+[warn]  2026-12-16 15:36:14 Read error at exomes chr1:55039870-55063570, trying again: IncompleteRead(129920 bytes read, 821 more expected)
+[info]  2026-12-16 15:36:23 exomes chr1: 400 of 1399 variants in gnomAD
+[warn]  2026-12-16 15:36:23 Read error at exomes chr11:116835839-116837384, trying again: IncompleteRead(59520 bytes read, 12924 more expected)
+[warn]  2026-12-16 15:36:28 Read error at exomes chr11:116835839-116837384, trying again: IncompleteRead(67968 bytes read, 4476 more expected)
+[info]  2026-12-16 15:36:39 exomes chr11: 107 of 568 variants in gnomAD
+[warn]  2026-12-16 15:36:40 Read error at exomes chr16:56961990-56983650, trying again: IncompleteRead(42381 bytes read, 5502 more expected)
+[warn]  2026-12-16 15:36:45 Read error at exomes chr16:56961990-56983650, trying again: IncompleteRead(38848 bytes read, 9035 more expected)
+[info]  2026-12-16 15:36:57 exomes chr16: 127 of 506 variants in gnomAD
+[warn]  2026-12-16 15:36:57 Read error at exomes chr2:21001746-21043933, trying again: IncompleteRead(100736 bytes read, 13949 more expected)
+[warn]  2026-12-16 15:37:02 Read error at exomes chr2:21001746-21043933, trying again: IncompleteRead(114112 bytes read, 573 more expected)
+[info]  2026-12-16 15:37:15 exomes chr2: 683 of 3366 variants in gnomAD
 [info]  2026-12-16 15:37:17 exomes chr22: 201 of 1566 variants in gnomAD
-[info]  2026-12-16 14:54:43 exomes chr5: 340 of 2668 variants in gnomAD
+[info]  2026-12-16 15:37:20 exomes chr5: 341 of 2669 variants in gnomAD
+[warn]  2026-12-16 15:37:20 Read error at exomes chr7:44513513-44540343, trying again: IncompleteRead(74048 bytes read, 3584 more expected)
+[warn]  2026-12-16 15:37:25 Read error at exomes chr7:44513513-44540343, trying again: IncompleteRead(75264 bytes read, 2368 more expected)
+[warn]  2026-12-16 15:37:35 Read error at exomes chr7:44513513-44540343, trying again: IncompleteRead(59520 bytes read, 18112 more expected)
+[warn]  2026-12-16 15:37:50 Read error at exomes chr7:44513513-44540343, trying again: IncompleteRead(72832 bytes read, 4800 more expected)
 [info]  2026-12-16 15:38:12 exomes chr7: 480 of 2603 variants in gnomAD
-[info]  2026-12-16 14:54:46 exomes: {'not_found': 10318, 'found': 2310}
-[info]  2026-12-16 14:54:49 genomes chr1: 103 of 1385 variants in gnomAD
-[info]  2026-12-16 14:54:50 genomes chr11: 25 of 569 variants in gnomAD
-[info]  2026-12-16 14:54:52 genomes chr16: 42 of 502 variants in gnomAD
-[info]  2026-12-16 14:54:54 genomes chr19: 7 of 20 variants in gnomAD
-[info]  2026-12-16 14:54:56 genomes chr2: 158 of 3315 variants in gnomAD
+[info]  2026-12-16 15:38:12 exomes: {'not_found': 10338, 'found': 2339}
+[warn]  2026-12-16 15:38:12 Read error at genomes chr1:55039870-55063570, trying again: IncompleteRead(216064 bytes read, 3971 more expected)
+[info]  2026-12-16 15:38:20 genomes chr1: 112 of 1399 variants in gnomAD
+[info]  2026-12-16 15:38:22 genomes chr11: 24 of 568 variants in gnomAD
+[warn]  2026-12-16 15:38:22 Read error at genomes chr16:56961990-56983650, trying again: IncompleteRead(71489 bytes read, 6603 more expected)
+[warn]  2026-12-16 15:38:28 Read error at genomes chr16:56961990-56983650, trying again: IncompleteRead(71499 bytes read, 6593 more expected)
+[warn]  2026-12-16 15:38:38 Read error at genomes chr16:56961990-56983650, trying again: IncompleteRead(75264 bytes read, 2828 more expected)
... 14 more line(s) omitted
```

Output:
```text
[info]  2026-12-16 15:36:14 12677 unique variants in data/processed/lipid_varannot_variants.tsv.gz
[warn]  2026-12-16 15:36:14 Read error at exomes chr1:55039870-55063570, trying again: IncompleteRead(129920 bytes read, 821 more expected)
[info]  2026-12-16 15:36:23 exomes chr1: 400 of 1399 variants in gnomAD
[warn]  2026-12-16 15:36:23 Read error at exomes chr11:116835839-116837384, trying again: IncompleteRead(59520 bytes read, 12924 more expected)
[warn]  2026-12-16 15:36:28 Read error at exomes chr11:116835839-116837384, trying again: IncompleteRead(67968 bytes read, 4476 more expected)
[info]  2026-12-16 15:36:39 exomes chr11: 107 of 568 variants in gnomAD
[warn]  2026-12-16 15:36:40 Read error at exomes chr16:56961990-56983650, trying again: IncompleteRead(42381 bytes read, 5502 more expected)
[warn]  2026-12-16 15:36:45 Read error at exomes chr16:56961990-56983650, trying again: IncompleteRead(38848 bytes read, 9035 more expected)
[info]  2026-12-16 15:36:57 exomes chr16: 127 of 506 variants in gnomAD
[warn]  2026-12-16 15:36:57 Read error at exomes chr2:21001746-21043933, trying again: IncompleteRead(100736 bytes read, 13949 more expected)
[warn]  2026-12-16 15:37:02 Read error at exomes chr2:21001746-21043933, trying again: IncompleteRead(114112 bytes read, 573 more expected)
[info]  2026-12-16 15:37:15 exomes chr2: 683 of 3366 variants in gnomAD
[info]  2026-12-16 15:37:17 exomes chr22: 201 of 1566 variants in gnomAD
[info]  2026-12-16 15:37:20 exomes chr5: 341 of 2669 variants in gnomAD
[warn]  2026-12-16 15:37:20 Read error at exomes chr7:44513513-44540343, trying again: IncompleteRead(74048 bytes read, 3584 more expected)
[warn]  2026-12-16 15:37:25 Read error at exomes chr7:44513513-44540343, trying again: IncompleteRead(75264 bytes read, 2368 more expected)
[warn]  2026-12-16 15:37:35 Read error at exomes chr7:44513513-44540343, trying again: IncompleteRead(59520 bytes read, 18112 more expected)
[warn]  2026-12-16 15:37:50 Read error at exomes chr7:44513513-44540343, trying again: IncompleteRead(72832 bytes read, 4800 more expected)
[info]  2026-12-16 15:38:12 exomes chr7: 480 of 2603 variants in gnomAD
[info]  2026-12-16 15:38:12 exomes: {'not_found': 10338, 'found': 2339}
[warn]  2026-12-16 15:38:12 Read error at genomes chr1:55039870-55063570, trying again: IncompleteRead(216064 bytes read, 3971 more expected)
[info]  2026-12-16 15:38:20 genomes chr1: 112 of 1399 variants in gnomAD
[info]  2026-12-16 15:38:22 genomes chr11: 24 of 568 variants in gnomAD
[warn]  2026-12-16 15:38:22 Read error at genomes chr16:56961990-56983650, trying again: IncompleteRead(71489 bytes read, 6603 more expected)
[warn]  2026-12-16 15:38:28 Read error at genomes chr16:56961990-56983650, trying again: IncompleteRead(71499 bytes read, 6593 more expected)
[warn]  2026-12-16 15:38:38 Read error at genomes chr16:56961990-56983650, trying again: IncompleteRead(75264 bytes read, 2828 more expected)
[info]  2026-12-16 15:38:55 genomes chr16: 45 of 506 variants in gnomAD
[warn]  2026-12-16 15:38:56 Read error at genomes chr2:21001746-21043933, trying again: IncompleteRead(229256 bytes read, 1461 more expected)
[info]  2026-12-16 15:39:03 genomes chr2: 174 of 3366 variants in gnomAD
[warn]  2026-12-16 15:39:03 Read error at genomes chr22:46198394-46198592, trying again: IncompleteRead(23484 bytes read, 13168 more expected)
[info]  2026-12-16 15:39:11 genomes chr22: 53 of 1566 variants in gnomAD
[info]  2026-12-16 15:39:13 genomes chr5: 57 of 2669 variants in gnomAD
[warn]  2026-12-16 15:39:13 Read error at genomes chr7:44513513-44540343, trying again: IncompleteRead(150528 bytes read, 564 more expected)
[warn]  2026-12-16 15:39:18 Read error at genomes chr7:44513513-44540343, trying again: IncompleteRead(143232 bytes read, 7860 more expected)
[info]  2026-12-16 15:39:30 genomes chr7: 128 of 2603 variants in gnomAD
[info]  2026-12-16 15:39:30 genomes: {'not_found': 12084, 'found': 593}
[info]  2026-12-16 15:39:30 Wrote 12677 variants to data/processed/lipid_gnomad_frequencies.tsv.gz

```
