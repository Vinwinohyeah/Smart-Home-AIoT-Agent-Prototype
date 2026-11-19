import Foundation
import CoreLocation
let query = String(data: FileHandle.standardInput.readDataToEndOfFile(), encoding: .utf8) ?? ""
func emit(_ value: [String: Any], code: Int32 = 0) -> Never {
    if let data = try? JSONSerialization.data(withJSONObject: value) {
        FileHandle.standardOutput.write(data)
    }
    exit(code)
}
let geocoder = CLGeocoder()
// No current-location request: only the address the user explicitly submits.
geocoder.geocodeAddressString(query) { places, error in
    if error != nil { emit(["error": "地图服务暂时没有返回结果，请核对城市与街道；不会猜测住宅位置。"], code: 1) }
    let results: [[String: Any]] = (places ?? []).prefix(5).compactMap { place in
        guard let location = place.location else { return nil }
        let address = [place.name, place.locality, place.administrativeArea, place.country].compactMap { $0 }.joined(separator: ", ")
        return ["label": address, "latitude": location.coordinate.latitude, "longitude": location.coordinate.longitude,
                "timezone": place.timeZone?.identifier ?? "", "source": "Apple 地址查询；不含户型与阳台朝向"]
    }
    emit(["results": results])
}
DispatchQueue.main.asyncAfter(deadline: .now() + 22) { emit(["error": "地址查询超时，请稍后重试或手动填写坐标。"], code: 1) }
RunLoop.main.run()
