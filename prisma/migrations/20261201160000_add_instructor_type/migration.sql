-- CreateEnum
CREATE TYPE "InstructorType" AS ENUM ('LEAD', 'DROP_IN');

-- AlterTable
ALTER TABLE "users"
    ALTER COLUMN "email" DROP NOT NULL,
    ALTER COLUMN "password_hash" DROP NOT NULL,
    ADD COLUMN "instructor_type" "InstructorType" NOT NULL DEFAULT 'LEAD';
