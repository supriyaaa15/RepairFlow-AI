SELECT t.name AS technician, s.service_date, make_time(s.start_hour, 0, 0) AS starts_at,
       make_time(s.start_hour + 1, 0, 0) AS ends_at, v.id AS visit_id, c.name AS customer,
       v.status, v.status = 'confirmed' AS dispatch_ready, v.review_reason
FROM visits AS v
JOIN technician_slots AS s ON s.id = v.slot_id
JOIN technicians AS t ON t.id = s.technician_id
JOIN customers AS c ON c.id = v.customer_id
WHERE s.service_date = (CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Kolkata')::date + 1
  AND v.status <> 'cancelled'
ORDER BY t.name, s.start_hour;
