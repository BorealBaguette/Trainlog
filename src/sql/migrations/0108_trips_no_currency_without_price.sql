-- Trips created without a price got the form's preselected currency and purchase date.
UPDATE trips SET currency = NULL, purchasing_date = NULL
WHERE price IS NULL AND (currency IS NOT NULL OR purchasing_date IS NOT NULL);
