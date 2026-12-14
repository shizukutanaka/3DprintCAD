# REPORT: 検証→補修パイプラインと修復差分の提示

## 1. 現状の実測

対象は `shizukutanaka/3DprintCAD` の現行 `main`（作業開始時点の先端 `f3d8577`）である。実測結果は次の通り。

- 検証は既に存在した。`src/core/analysis/mesh_validator.py` の `validate_mesh()` は watertight、winding、volume、壁厚、overhang、small feature 等の issue を `MeshValidationResult` として返す。
- 補修も既に存在した。`src/core/analysis/mesh_repair.py` の `MeshRepairer` は `fill_holes`、`fix_winding`、`remove_duplicates`、`merge_vertices`、`remove_degenerate`、`thicken_walls`、`smooth_surface`、`fix_normals`、`remove_noise` 等を実行できる。
- 既存 `_create_repair_plan()` には限定的な順序はあった（重複/退化の除去を先頭、代表的な一部 issue に応じた構造補修、`fix_normals` を末尾）。ただし、それは `MeshRepairer` 内部の private なヒューリスティックで、検証 issue から補修操作への網羅的な対応表や、呼び出し側へ返す確定計画ではなかった。
- 補修前後の比較は `repair_summary` の頂点数/面数程度に留まり、体積、外形寸法、bbox、watertight/winding/is_volume の状態遷移、形状変化か表現変化かの区別を含む構造化差分は無かった。
- CLI/Web/API/分散処理/自動補修の各経路は個別に `repair_mesh()` を呼んでおり、「検証 → 確定計画に従って補修 → 再検証 → 差分提示」を一つの契約として固定する層は無かった。

したがって既存同等機能の重複実装とは判断せず、不足していた共通パイプライン層と構造化差分だけを追加した。

## 2. 実装内容

### 2.1 固定順パイプライン

新規モジュール `src/core/analysis/validate_repair_pipeline.py` を追加した。中心 API は `validate_and_repair_mesh()` で、次の順序を固定する。

1. 補修前スナップショット取得
2. `validate_mesh()` による初回検証
3. issue code からの確定的な補修計画生成
4. 計画済み操作列を明示指定して補修実行
5. 補修後スナップショット取得
6. `validate_mesh()` による再検証
7. before/after の構造化差分生成

補修計画は `create_repair_plan()` で生成し、次の順序に固定した。

1. canonical preparation: `remove_duplicates` → `merge_vertices` → `remove_degenerate`
2. issue 駆動の構造補修: `fill_holes` → `fix_winding` → `remove_noise` → `smooth_surface` → `thicken_walls`
3. terminal operation: `fix_normals`

issue から操作への対応は `ISSUE_REPAIR_MAPPING` に明示した。`GEOM_WATERTIGHT`、volume/boundary/watertight 系は `fill_holes`、winding/normal 系は `fix_winding`、自己交差は `remove_noise` と `smooth_surface`、薄壁系は `thicken_walls`、重複/退化/non-manifold 系は対応する準備操作に割り当てる。`thicken_walls` は形状を大きく変え得るため、既存の補修方針に合わせて aggressive 指定時だけ計画に入る。

既存 `MeshRepairer.repair_mesh()` には keyword-only の `repair_plan` 引数を追加し、外部から確定済み計画を渡せるようにした。従来どおり計画未指定なら内部計画へ fallback するため、既存の直接呼び出し互換は維持している。

### 2.2 修復差分の構造化

`MeshGeometrySnapshot` は次を記録する。

- 頂点数、面数、辺数、連結成分数
- 表面積
- 体積（closed volume の場合のみ `volume_mm3`、開放メッシュでは `volume_measurement: "unreliable_open_mesh"` とする）
- signed volume
- bounding box の寸法、min/max、対角長
- watertight、winding consistent、is_volume
- 頂点座標、面 topology、両者を合成した geometry hash

`MeshGeometryDiff` は before/after/差分量/状態遷移を JSON 化可能な辞書で返す。さらに、平行移動のような剛体変換と実形状変化を分けるため、頂点 cloud の重心を除去した最近傍距離（mean/max）を計算する。次の 2 フラグを区別する。

- `representation_changed`: メッシュ表現（頂点/面データ）が変わった
- `shape_changed`: bbox、表面積、体積、または点 cloud 偏差が許容差を超えて変わった

この点 cloud 偏差は厳密な surface-to-surface Hausdorff 距離ではなく、実装済み依存だけで計算できる近似指標である。ただし「黙って形が変わったか」を利用者が判断する材料として、寸法・体積・状態遷移と併せて返す。

### 2.3 呼び出し経路への接続

既存の公開応答の key は削除・変更せず、追加のみとした。

- `src/web/api.py` の `/api/repair/<file_id>`: `repair_diff` と `repair_pipeline` を追加返却し、再検証はパイプライン結果を使う。
- `src/cli_main.py`: repair 実行時と aggressive repair recovery 時に、CLI JSON result へ `repair_diff` / `repair_pipeline` を載せる。主経路の `validation_after_repair` はパイプラインの再検証結果を使う。
- `src/web/materials_workflow_api.py`: workflow の auto-repair で同じ差分と計画を run record に返す。
- `src/core/automation.py`: auto-repair の結果にも同じ情報を返す。
- `src/cloud/distributed_processor.py`: distributed `repair` task でも同じ情報と `validation_after_repair` を返す。

`repair_pipeline` には少なくとも次を含める。

- `sequence`: `["validate", "repair", "revalidate"]`
- `repair_plan`: 実際に適用した確定操作列
- `issue_operation_mapping`: 検出 issue code ごとの補修操作
- `unrepairable_issue_codes`: 自動形状補修に対応付けない issue code

## 3. テスト追加

新規 `tests/test_validate_repair_pipeline.py` では次を検証した。

- issue の検出順に左右されず操作列が固定順になること
- aggressive=False では `thicken_walls` が入らないこと
- printability 系の unmapped issue だけでは形状変更補修が走らないこと
- detailed validator 系 code でも同じ固定順になること
- validate→repair→revalidate が実際に実行され、壊れたメッシュの差分が返ること
- JSON シリアライズ可能であること（closed volume が無い場合の `None` delta を含む）
- 剛体平行移動は `representation_changed=True` かつ `shape_changed=False`、実形状変更は `shape_changed=True` と区別されること
- 空メッシュでも例外なく構造化差分が返ること

既存テストは weakening していない。既存ファイルへの変更は assertion 追加のみで、skip 追加、assertion 削除、mock による隠蔽は行っていない。

- `tests/test_web_api_3d.py`: Web repair endpoint と auto-repair endpoint の差分/計画を追加検証
- `tests/test_materials_and_workflow.py`: workflow の auto-repair で差分/計画を追加検証
- `tests/test_end_to_end_integration.py`: CLI repair workflow と distributed repair task で差分/計画を追加検証

## 4. 実走した検証

Python は `python3.12`、依存は作業ツリー内 `.venv` に導入した。`pytest` は pyproject の coverage addopts を外して `-o addopts=''` で実行した。

### 4.1 最終関連テスト

```bash
.venv/bin/python -m pytest \
  tests/test_mesh_validator.py \
  tests/test_mesh_repair.py \
  tests/test_validate_repair_pipeline.py \
  tests/test_web_api_3d.py \
  tests/test_materials_and_workflow.py \
  tests/test_end_to_end_integration.py \
  -q -o addopts=''
```

結果: **79 passed, 1 skipped, 21 warnings**。

### 4.2 全テスト

```bash
.venv/bin/python -m pytest tests -q -o addopts=''
```

単一プロセスで全件を一括実行した結果: **331 passed, 1 skipped, 6 failed, 39 warnings**（141.12 秒）。失敗した 6 件はいずれも HTTP 429 で、メッシュ処理 assertion ではなかった。

- `tests/test_resin_drain_vent_sdf.py::test_resin_drain_api_endpoint_and_stl_downloads`
- `tests/test_split_connectors.py::test_split_connectors_api_endpoint_and_stl_downloads`
- `tests/test_supports_orient_repair.py::test_web_api_supports_and_auto_orient_end_to_end`
- `tests/test_text_emboss_sdf.py::test_mesh_emboss_api_endpoint_and_stl_download`
- `tests/test_thermal_warping_sim.py::test_thermal_risk_api_endpoint_end_to_end`
- `tests/test_wall_thickness_and_decimation.py::test_wall_thickness_and_decimate_api_endpoints_end_to_end`

原因は既存のプロセス内 singleton rate limiter である。`src/core/rate_limiter.py` では `/api/upload` が 60 秒あたり 10 件 + burst 2 件に制限され、client id は IP と User-Agent から作られる。decorator には TESTING 時の bypass があるが、`RATELIMIT_ENABLED` が false の場合だけ有効で、実際の app 初期化後は `RATELIMIT_ENABLED=True` になっていた。全件一括実行では Flask test client が同じ `127.0.0.1`/既定 User-Agent を使い、複数の独立テスト module にまたがって counter が残るため、後半の upload が 429 になる。今回の変更で rate limiter や upload endpoint の制限値は変更していない。

上記 6 件を個別の pytest プロセスで再実行した結果は次節に記す。

### 4.3 rate-limit で失敗した 6 件の個別再実行

```bash
for spec in \
  tests/test_resin_drain_vent_sdf.py::test_resin_drain_api_endpoint_and_stl_downloads \
  tests/test_split_connectors.py::test_split_connectors_api_endpoint_and_stl_downloads \
  tests/test_supports_orient_repair.py::test_web_api_supports_and_auto_orient_end_to_end \
  tests/test_text_emboss_sdf.py::test_mesh_emboss_api_endpoint_and_stl_download \
  tests/test_thermal_warping_sim.py::test_thermal_risk_api_endpoint_end_to_end \
  tests/test_wall_thickness_and_decimation.py::test_wall_thickness_and_decimate_api_endpoints_end_to_end
do
  .venv/bin/python -m pytest "$spec" -q -o addopts=''
done
```

結果: **6 件とも 1 passed**（split connectors では既存依存 API の deprecation warning 1 件）。したがって、全件一括実行の 6 失敗は rate limiter の共有状態に起因する実行形態依存であって、今回追加した差分/パイプライン assertion の失敗ではない。ただし単一プロセス全件実行そのものは green ではないため、この報告では「全テスト合格」とは記載しない。

## 5. 未検証事項・制約

- Web UI 上での人間向け差分レンダリングまでは実装していない。今回の範囲では API/CLI/workflow/distributed/auto-repair が JSON 構造で差分を返し、表示可能なデータを提供するところまでである。
- 点 cloud 偏差は厳密な表面間 Hausdorff 距離ではない。頂点分布に依存する近似であり、三角形分割だけが大きく変わった場合に過大評価される可能性はある。そのため単独ではなく、bbox/表面積/体積/状態遷移と併記している。
- `thicken_walls` の実効的な品質は入力形状依存であり、既存実装の動作を変えていない。今回検証したのは aggressive 指定時のみ計画へ入ることと、差分が返ることである。
- 外部スライサーや実プリンタでの造形確認はしていない。

## 6. 選ばなかった案と理由

- **既存 `repair_mesh()` の内部だけを変更する案**: 既存 private heuristic を強化するだけでは、呼び出し側が確定計画と差分を同じ契約で受け取れない。パイプライン層を新設し、`MeshRepairer` は操作実行器として再利用する形にした。
- **trimesh の boolean/外部 CGAL 依存による厳密形状差分**: 新規依存やネイティブ依存を伴い、今回の「新規依存は原則禁止」に反する。既存依存で計算できる近似偏差と幾何指標差分に留めた。
- **公開 API から差分だけを別 endpoint で返す案**: endpoint 追加は API 面を広げ、既存利用者が repair 応答だけでは差分を得られない。既存応答へ additive に含める方が小さな変更で済む。
- **`thicken_walls` を標準計画に入れる案**: 壁厚検出だけで形状を大幅変更する恐れがある。既存の aggressive 概念を維持し、デフォルトでは形状侵襲の大きい操作を避けた。

## 7. ループへの還元

- 「機能がある」だけでなく、横断経路（CLI/Web/workflow/distributed/auto-repair）が同じ契約を返すかを確認する必要がある。今回も単体機能は存在したが、横断の一貫したパイプラインが欠けていた。
- 修復・最適化系は boolean の成功/失敗だけでなく、不可逆な形状変更を説明可能なメトリクスで返すべきである。特に体積は開放メッシュでは信頼できないため、数値だけでなく測定の信頼性ラベルを返す設計が有効である。
- 剛体変換と形状変化の区別は 3D 領域以外の「正規化済みデータ差分」にも転用できる。まず不変量を確認し、次に表現差分と意味差分を分けると、過剰な差分表示を減らせる。
- テストが shared rate limiter に依存する Web テストでは、全件一括実行と個別実行で結果が変わる。報告では全件実行結果だけでなく、失敗の再現条件と個別再実行を分けて記録すべきである。

## 8. 変更ファイル概略

- 新規: `src/core/analysis/validate_repair_pipeline.py`
- 新規: `tests/test_validate_repair_pipeline.py`
- 更新: `src/core/analysis/mesh_repair.py`
- 更新: `src/web/api.py`
- 更新: `src/web/materials_workflow_api.py`
- 更新: `src/cli_main.py`
- 更新: `src/core/automation.py`
- 更新: `src/cloud/distributed_processor.py`
- 更新: `tests/test_web_api_3d.py`
- 更新: `tests/test_materials_and_workflow.py`
- 更新: `tests/test_end_to_end_integration.py`
- 新規: `LANE-CHECKPOINT.md`, `REPORT.md`
