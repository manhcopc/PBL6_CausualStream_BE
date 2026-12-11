"""Edge R1 action labels pinned by the bundled causal-edge pipeline."""

EDGE_ACTIONS = {
    "person_talks_to_person": "Nói chuyện với người khác",
    "person_sits_down": "Ngồi xuống",
    "person_stands_up": "Đứng dậy",
    "person_enters_vehicle": "Vào xe",
    "person_exits_vehicle": "Ra khỏi xe",
    "person_opens_vehicle_door": "Mở cửa xe",
    "person_closes_vehicle_door": "Đóng cửa xe",
    "person_loads_vehicle": "Chất đồ lên xe",
    "person_unloads_vehicle": "Dỡ đồ khỏi xe",
    "person_opens_facility_door": "Mở cửa ra vào",
    "person_closes_facility_door": "Đóng cửa ra vào",
    "person_enters_scene_through_structure": "Đi vào qua cửa",
    "person_exits_scene_through_structure": "Đi ra qua cửa",
    "person_carries_heavy_object": "Mang vật nặng",
    "person_picks_up_object": "Nhặt vật",
    "person_puts_down_object": "Đặt vật xuống",
    "person_transfers_object": "Chuyển vật",
    "person_reads_document": "Đọc tài liệu",
    "person_interacts_with_laptop": "Tương tác với máy tính xách tay",
    "person_talks_on_phone": "Nói chuyện điện thoại",
    "person_texts_on_phone": "Nhắn tin điện thoại",
    "person_rides_bicycle": "Đi xe đạp",
}


def edge_image_allowed(action_label: str | None, target_actions: list[str] | None) -> bool:
    return bool(action_label in EDGE_ACTIONS and (not target_actions or action_label in target_actions))
