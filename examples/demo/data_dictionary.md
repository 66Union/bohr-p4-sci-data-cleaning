# 数据字典 · 示例（合成数据）

| name | description | unit | type | range | missing | key |
| --- | --- | --- | --- | --- | --- | --- |
| `sample_id` | 样品编号 | - | text | S-01..S-08 | 空 | yes |
| `site` | 点位 | - | text | A..E | 空 | no |
| `sampling_date` | 采样日期 | - | date | 2024-01-01..2024-12-31 | 空 | no |
| `temp_C` | 水温 | °C | number | 0..45 | 空/-999 | no |
| `nitrate_mgL` | 硝酸盐氮 | mg/L | number | 0..50 | 空/ND/<LOD | no |
| `remark` | 备注 | - | text | 自由文本 | 空 | no |