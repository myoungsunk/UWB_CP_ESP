# Mode 8 G12 정지 실기와 가상 주행·회전

정지 실기 세션은 `2290440025`입니다. Stage 6에서 200 ms·2 Mbps로 72거래를 수집했습니다. 이 기록의 장치는 기존 G10 앵커 앱과 G12 실기용 태그 앱을 사용했습니다. 태그 앱 SHA-256은 `82380b617f8092fca84d7c2f5db95902bd0972f7d194de9ba8cb89c4ea717b68`입니다. PR 기준 커밋은 `9134d838c592765d4b7791ecabcae035c7014a8a`이며, 새 통합 이미지의 빌드 증거는 [통합 빌드](integration_build.json)에 있습니다. 통합 이미지는 플래시하지 않았습니다. 통합 소스로 아래의 정지 원본과 가상 궤적을 다시 검증했습니다.

| 검증 항목 | 결과 |
|---|---:|
| P1 / P2 공통 지연축 및 전력 그리드 | 72/72 / 72/72 |
| A·B 전체 마커 | 각 29/29 |
| A / B 검증 표본 RMS | 0.161 / 0.154 ms |
| A / B 전체 마커 ROS 정합 최대 상한 | ±1.293 / ±1.246 ms |
| 앵커 TX 원시 타임스탬프 364건의 최대 상한 | ±1.398 ms |
| 최종 RFB8 누락, CRC 오류, 복원 실패, 펌웨어 주기 초과 | 각 0건 |
| USB 조각 CRC 오류 | 앵커 219 / 태그 416건 |

앵커 레코드 1개는 FEC만으로 복원되지 않아 원본 재전송을 거쳐 회수했습니다. 양쪽 STOP·DRAIN·921600 복귀를 확인했습니다. 관련 거래 및 장치 응답은 [실기 수집 영수증](rf_strict_01/capture_receipt.json)과 [시간축 판정](verdict_strict_01.json)에 있습니다.

이전 B 마커 `380763165`는 명령 수신 뒤 0.135 ms에 DW1000 읽기를 시작했으며, UART 응답은 직전 CIR 레코드 뒤에서 약 154 ms를 기다렸습니다. ESP 내부 시간을 뺀 8.363 ms는 기존 USB·Pi 관측으로 분해할 수 없었습니다. [B 마커 원시 로그](b_marker_380763165/sync_markers.jsonl)와 [이전 판정](b_marker_380763165/verdict_04.json)을 보존했습니다.

태그는 RF 안전 구간에서 SYS_TIME을 읽고, Pi는 USB 읽기 시각과 CIR 복원을 분리합니다. 통합본에서는 시간 토큰이 필요한 수집기에만 `SYNC_MARK2`를 사용합니다. 기존 운영 수집기는 `SYNC_MARK`의 기존 프레임과 응답 형식을 계속 사용합니다. 검증기는 전체 마커를 포함해 같은 DW1000 시계의 앞뒤 관측을 교차합니다. 단일 USB 관측으로 계산한 최대 상한은 이 데이터에서도 5.316 ms입니다. 앵커는 POLL·RESPONSE 원시 하드웨어 시각을 양단에서 대조한 후 같은 앵커 시계의 TX 차이를 적용합니다. 정합 상한에는 DW1000 속도 ±1000 ppm과 앵커 계산의 방향당 1 µs 여유가 적용됐습니다.

가상 직진 0.2 m/s와 제자리 90° 회전 궤적에 POLL·P1·P2 216/216건을 연결했습니다. 의도적으로 10 ms 이동한 216/216건이 기각됐습니다. 로봇은 정지 상태였고 가상 재생의 판정 범위는 시간 매핑입니다. [가상 검증 영수증](virtual_motion_verified/receipt.json) · [이벤트 대조표](virtual_motion_verified/virtual_rf_join.csv)

## 원시 파일과 재현

- [앵커·태그 UART 및 RFB8](rf_strict_01), [Pi USB 바이트·시각 원본](pi), [ROS bag·CSV](ros_strict_01), [SHA-256 목록](SHA256SUMS)
- Pi와 PC의 `tag.rfb8` 및 `tag.uart`는 SHA-256이 일치하므로 PC 경로에 한 벌을 게시했습니다. Pi와 PC의 JSONL은 각각 보존했습니다. [Pi 수집 영수증](pi/pi_durable_capture.json)은 스트림 디코더의 시작 전 바이트와 유효 RFB8 기록을 별도로 집계합니다.

아래 명령은 패키지의 `operational/`에서 실행합니다. Python 의존성은 `numpy==2.2.4`, `pyserial==3.5`입니다.

```bash
evidence=evidence/g12_20261115
(cd "$evidence" && sha256sum -c SHA256SUMS)
replay=$(mktemp -d)
python host/verify_sync.py --sync-markers "$evidence/pi/sync_markers.jsonl" \
  --capture-dir "$evidence/rf_strict_01" --ros-clock-check "$evidence/ros_clock_strict_01.json" \
  --ros-rf-check "$evidence/ros_rf_strict_01.json" --usb-read-clock "$evidence/pi/usb_reads.csv" \
  --out "$replay/verdict.json"
python host/g12_virtual_motion.py --capture "$evidence/rf_strict_01" \
  --verdict "$replay/verdict.json" --ros-csv "$evidence/ros_strict_01/ros_csv" --out "$replay/virtual"
cmp "$evidence/virtual_motion_verified/virtual_rf_join.csv" "$replay/virtual/virtual_rf_join.csv"
```

질문 ID는 MODE8-ACCEPTANCE-001 G12입니다. 적용한 구현 계약 SHA-256은 COMMON_CONTRACT `a5cca7d8a8d5f20f4a89ea9b6509da0b8d7506626aac4a47fa1d27891ff5ebdb`, ROLE_IMPLEMENTER `2380fb1fe7302870a6c2d825cc2e65a73e91138677e095b4e51db43ab9ea90da`입니다.
