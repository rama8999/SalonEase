-- =====================================================
--  SALON MANAGEMENT SYSTEM  -  MySQL 8 schema + demo data
--  Run once:  mysql -u root -p < salon.sql
--  (or open in MySQL Workbench and press the lightning button)
-- =====================================================
create database if not exists salondb;
use salondb;

-- Same user/password that app.py uses by default (.env DB_USER / DB_PASSWORD)
create user if not exists 'flaskuser'@'localhost' identified by 'admin';
grant all privileges on salondb.* to 'flaskuser'@'localhost';
flush privileges;

-- ---------- ADMIN ----------
create table if not exists admindata(
    adminid binary(16) primary key,
    admin_username varchar(50) not null,
    admin_useremail varchar(50) unique key not null,
    admin_userpassword varbinary(255) not null,
    admin_useraddress tinytext not null,
    admin_profile_image varchar(20),
    admin_phone_no varchar(12),
    otp char(6),
    otp_expiry_time datetime,
    account_status enum('active','inactive')
);

-- ---------- CUSTOMER ----------
create table if not exists userdata(
    userid binary(16) primary key,
    username varchar(50) not null,
    useremail varchar(50) unique key not null,
    useraddress varchar(70) not null,
    userphone varchar(20) unique key,
    userpassword varbinary(255) not null,
    usergender enum('male','female','other'),
    otp char(6),
    otp_expiry_time datetime,
    account_status enum('active','inactive')
);

-- ---------- SERVICES (replaces "items") ----------
create table if not exists services(
    serviceid binary(16) primary key,
    service_name varchar(100) not null,
    service_description text,
    service_price decimal(10,2) not null,
    duration_minutes int unsigned not null default 30,
    service_category enum('hair','skin','nails','makeup','spa','bridal') not null default 'hair',
    service_image varchar(50),
    service_status enum('active','inactive') not null default 'active',
    added_by binary(16) not null,
    foreign key(added_by) references admindata(adminid) on update cascade on delete cascade
);

-- ---------- STAFF / STYLISTS ----------
create table if not exists staff(
    staffid binary(16) primary key,
    staff_name varchar(50) not null,
    staff_phone varchar(20),
    specialization varchar(100),
    staff_status enum('available','on_leave') not null default 'available',
    added_by binary(16) not null,
    foreign key(added_by) references admindata(adminid) on update cascade on delete cascade
);

-- ---------- APPOINTMENTS (replaces "orders") ----------
create table if not exists appointments(
    appointmentid int unsigned primary key auto_increment,
    userid binary(16) not null,
    serviceid binary(16),
    service_name varchar(100) not null,
    price decimal(10,2) not null,
    staffid binary(16),
    appointment_date date not null,
    appointment_time time not null,
    status enum('pending','confirmed','completed','cancelled') not null default 'pending',
    payment_status enum('unpaid','paid') not null default 'unpaid',
    notes varchar(255),
    payment_method enum('online','cash'),
    razorpay_orderid varchar(100),
    razorpay_paymentid varchar(100),
    paid_at datetime,
    created_at datetime default now(),
    foreign key(userid) references userdata(userid) on update cascade on delete cascade,
    foreign key(serviceid) references services(serviceid) on update cascade on delete set null,
    foreign key(staffid) references staff(staffid) on update cascade on delete set null
);

-- =====================================================
--  DEMO DATA  (safe to re-run: uses fixed ids / insert ignore)
--  Admin    : admin@salon.com    / Admin@123
--  Customer : customer@salon.com / Customer@123
-- =====================================================
insert ignore into admindata(adminid,admin_username,admin_useremail,admin_userpassword,admin_useraddress,account_status)
values(unhex(replace('11111111-1111-1111-1111-111111111111','-','')),'Salon Admin','admin@salon.com',
'$2b$10$sap.xTqbx8AEWcK4tnhlNOKTCsvLxwvnL3NagU0wWXpF/jVPWU6JW','Main Street, Tanuku','active');

insert ignore into userdata(userid,username,useremail,useraddress,userphone,userpassword,usergender,account_status)
values(unhex(replace('22222222-2222-2222-2222-222222222222','-','')),'Demo Customer','customer@salon.com','Gandhi Road, Tanuku','9999999999',
'$2b$10$I3/SQZLGCh0e0rFemwXzgu6a48bQlUBiXypFLHiwBPRv1qIeFwvyO','female','active');

insert into services(serviceid,service_name,service_description,service_price,duration_minutes,service_category,added_by)
select uuid_to_bin(uuid()),t.n,t.d,t.p,t.m,t.c,unhex(replace('11111111-1111-1111-1111-111111111111','-',''))
from (
  select 'Haircut & Styling' n,'Professional cut and blow-dry styling' d,300.00 p,45 m,'hair' c union all
  select 'Hair Coloring','Full colour with premium products',1800.00,120,'hair' union all
  select 'Classic Facial','Deep cleansing facial for glowing skin',900.00,60,'skin' union all
  select 'Manicure','Nail shaping, care and polish',450.00,45,'nails' union all
  select 'Party Makeup','Complete makeup for parties and events',2500.00,90,'makeup' union all
  select 'Full Body Spa','Relaxing full body massage',3000.00,90,'spa' union all
  select 'Bridal Package','Makeup, hair and draping for the bride',12000.00,240,'bridal'
) t
where not exists (select 1 from services);

insert into staff(staffid,staff_name,staff_phone,specialization,added_by)
select uuid_to_bin(uuid()),t.n,t.p,t.s,unhex(replace('11111111-1111-1111-1111-111111111111','-',''))
from (
  select 'Priya' n,'9000000001' p,'Hair stylist' s union all
  select 'Anitha','9000000002','Makeup artist' union all
  select 'Ravi','9000000003','Spa therapist'
) t
where not exists (select 1 from staff);

select 'Salon database ready' as message;
